"""SQLite storage for the optional History dashboard tab.

The database is derived from the miner's journal (``journal.py``): the
importer (``importer.py``) adds journal records up, and the query methods here
serve the ``/history`` API.  It lives beside the per-streamer analytics JSON,
in its own file, because history needs indexed range queries.

Raw rows are kept for ``DEFAULT_RETENTION_DAYS``; the small ``daily_stats``
and ``daily_game_stats`` rollups and the claimed ``drops`` are kept forever,
so all-time totals survive pruning.

``PRAGMA user_version`` identifies the schema.  Versions 1-3 were written by
development builds of the snapshot-based recorder; such a database is moved
aside and rebuilt (it is derived data).  Version 4 is upgraded in place to 5
(drops and game totals): the journal it was imported from is gone.
"""

import errno
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from TwitchChannelPointsMiner.constants import (
    WATCH_STREAK_CLOCK_SKEW_SECONDS,
    WATCH_STREAK_STREAM_GAP_SECONDS,
)
from TwitchChannelPointsMiner.history import DEFAULT_RETENTION_DAYS

logger = logging.getLogger(__name__)

HISTORY_SCHEMA_VERSION = 5
# Older versions came from the snapshot-based development recorder.
_FIRST_JOURNAL_SCHEMA = 4
SECONDS_PER_DAY = 24 * 60 * 60

# Records further apart than this start a new watch session, and an open
# session or a crashed run's stream stops showing as active this long after
# its newest record.
SESSION_GAP_SECONDS = 180

# A drop (by its id) is claimed at most once by an account: drop ids are
# unique, and each repeat of a quest's reward group is a drop of its own
# ("<group>#<n>").  So claims of the same drop are the same claim, whenever
# each was written and whatever category (game) each names: one imported
# from the dashboard's Drops data (which can list a drop under more than
# one), a journalled one, and one recorded as deleted.

# The tables ``all_streamers`` lists streamers from, each with when it last
# saw a streamer: (table, an epoch time column or None, a ``YYYY-MM-DD`` day
# column or None).  ``deleted_streamers`` is not one of them: it is where a
# delete records itself.
_STREAMER_LAST_SEEN = (
    ("points", "MAX(ts)", None),
    ("events", "MAX(ts)", None),
    ("watch_sessions", "MAX(MAX(last_seen_at, COALESCE(ended_at, 0)))", None),
    ("streams", "MAX(MAX(last_seen_at, COALESCE(ended_at, 0)))", None),
    ("daily_stats", "MAX(COALESCE(last_seen, first_seen))", "MAX(day)"),
    ("counted_broadcasts", None, "MAX(day)"),
    ("daily_game_stats", None, "MAX(day)"),
    ("drops", "MAX(ts)", None),
)

# The points messages and spends already counted: per-streamer rows a delete
# clears, but which ``all_streamers`` does not read.  They carry no time and
# are indexed only on ``run``, so grouping them by streamer would scan both
# on every refresh of the list, and they can't name a streamer the list
# would miss: the importer writes a key row only together with a ``points``
# row and a ``daily_stats`` row for the same streamer, in the same journal
# line's savepoint (``JournalImporter._apply_points`` and ``_apply_spend``).
# ``daily_stats`` is never pruned (``apply_retention``), while key rows are
# pruned by run (``_apply_run_start``), and a delete clears all of them in
# one transaction.
_STREAMER_KEY_TABLES = ("points_keys", "spend_keys")

# Every table holding per-streamer rows, in the order a delete clears them:
# the tables the list reads, and the key tables.
_STREAMER_TABLES = (
    tuple(table for table, _, _ in _STREAMER_LAST_SEEN) + _STREAMER_KEY_TABLES
)

# The tables with an index that starts with ``streamer``, so the names they
# hold can be read one index seek per name (``HistoryStore._table_names``)
# instead of reading every row.
_STREAMER_INDEXED_TABLES = frozenset(
    (
        "streams",
        "watch_sessions",
        "points",
        "events",
        "counted_broadcasts",
        "drops",
        "daily_game_stats",
    )
)

# The tables ``streamer_detail`` reads besides ``daily_stats``, which it
# resolves a streamer's stored names from (``_detail_names`` reads
# ``daily_stats``'s names another way).  Not the key tables: the drill-down
# doesn't show them, and they have no index on ``streamer``.
_DETAIL_NAME_TABLES = (
    "watch_sessions",
    "streams",
    "events",
    "points",
    "drops",
    "daily_game_stats",
)


def utc_day(timestamp):
    """Return the UTC calendar day for ``timestamp`` as ``YYYY-MM-DD``."""

    return time.strftime("%Y-%m-%d", time.gmtime(float(timestamp)))


def day_start(day):
    """Return the UTC epoch second at which ``day`` starts."""

    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def _float_or_none(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def earliest_held(connection):
    """The earliest time of a journal record the database holds, or None
    when it holds none.  Only times recorded as they happened count: a
    watch session or a stream starts before the record that reports it.
    The daily totals count too: retention keeps them after it prunes the
    rows they were added from."""

    earliest = None
    for statement in (
        "SELECT MIN(started_at) FROM runs",
        "SELECT MIN(ts) FROM points",
        "SELECT MIN(ts) FROM events",
        "SELECT MIN(first_seen) FROM daily_stats",
    ):
        value = connection.execute(statement).fetchone()[0]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if earliest is None or value < earliest:
                earliest = float(value)
    return earliest


def clean_streamer(streamer):
    return str(streamer or "").strip().lower()


def first_window_day(now, days):
    """Return the first UTC day of a ``days``-long window ending today.

    ``days=1`` is today only, so every query that takes ``days`` covers the
    same calendar days as the daily chart.
    """

    days = max(1, int(days))
    return utc_day(float(now) - ((days - 1) * SECONDS_PER_DAY))


def _logical_stream_window(live_stream, streams):
    """Return the broadcast ids and start of the current logical stream.

    Twitch treats a broadcast that starts less than 30 minutes after the
    previous one ended as the same stream for watch-streak purposes.  Like
    the watch-streak cache, History allows for the two clocks and counts only
    a gap under 30 minutes minus twice WATCH_STREAK_CLOCK_SKEW_SECONDS (26
    minutes), so the badge agrees with whether the miner farms it.  Only an
    end the miner observed (an ``offline`` record) proves such a gap, and
    not one without a time it was last seen live (``offline_unverified``).
    """

    broadcast_id = str(live_stream.get("broadcast_id") or "").strip()
    broadcast_ids = {broadcast_id} if broadcast_id else set()
    current_started_at = float(live_stream.get("started_at") or 0.0)
    logical_started_at = current_started_at
    for previous in reversed(streams or []):
        previous_id = str(previous.get("broadcast_id") or "").strip()
        if not previous_id or previous_id == broadcast_id:
            continue
        previous_started_at = float(previous.get("started_at") or 0.0)
        if previous_started_at >= current_started_at:
            continue
        if previous.get("ended_at") is None or previous.get("end_reason") != "offline":
            break
        gap = current_started_at - float(previous["ended_at"])
        # The watch-streak cache's limit (WatchStreakCache.
        # claimed_at_for_logical_stream), so the badge agrees with whether
        # the miner farms the streak again.
        if gap <= 0 or gap >= (
            WATCH_STREAK_STREAM_GAP_SECONDS - 2 * WATCH_STREAK_CLOCK_SKEW_SECONDS
        ):
            break
        broadcast_ids.add(previous_id)
        current_started_at = previous_started_at
        logical_started_at = previous_started_at
    return broadcast_ids, logical_started_at


def _live_streak_at(live_stream, streams, streak_claims):
    """When the streamer's watch streak was claimed in the current logical
    stream, or None.  ``streams`` is their stream history, oldest first;
    ``streak_claims`` their streak events as ``(ts, broadcast id or None)``."""

    broadcast_ids, started = _logical_stream_window(live_stream, streams)
    # Older events (and imports from the analytics JSON) carry no broadcast
    # id. An award sent after the logical stream began belongs to it: a
    # delayed award for an ended broadcast can only be this close when
    # Twitch counts the two as one stream.
    claimed = []
    for ts, broadcast_id in streak_claims:
        if broadcast_id is not None:
            belongs = broadcast_id in broadcast_ids
        else:
            belongs = ts >= started
        if belongs:
            claimed.append(ts)
    return max(claimed) if claimed else None


def _observe_current(item):
    """Move a streamer summary's ``last_seen`` up to its open watch session's
    or live stream's newest record."""

    observed = [item.get("last_seen")]
    if item["active_watch"] is not None:
        observed.append(item["active_watch"].get("last_seen_at"))
    if item["live_stream"] is not None:
        observed.append(item["live_stream"].get("last_seen_at"))
    observed = [value for value in observed if value is not None]
    if observed:
        item["last_seen"] = max(observed)


def _metadata_broadcast_id(raw):
    try:
        metadata = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("broadcast_id")
    return str(value) if value not in (None, "") else None


def watch_streak_confirmed_key(streamer, broadcast_id):
    """The dedupe key of a broadcast's ``watch_streak_confirmed`` event: one
    row per broadcast, however often the miner confirms it."""

    return f"wsc:{streamer}:{broadcast_id}"


def _merge_watch_streak_confirmations(connection):
    """Fold the ``watch_streak_confirmed`` rows that earlier builds stored per
    confirmation (keyed by journal position) into one row per broadcast,
    keeping the newest time, as the importer now stores them."""

    merged: dict[str, tuple[list[Any], Any]] = {}
    for row in connection.execute("""
            SELECT id, streamer, ts, metadata FROM events
            WHERE type = 'watch_streak_confirmed' AND dedupe_key NOT LIKE 'wsc:%'
            """).fetchall():
        broadcast_id = _metadata_broadcast_id(row["metadata"])
        if broadcast_id is None:
            continue
        key = watch_streak_confirmed_key(row["streamer"], broadcast_id)
        ids, ts = merged.get(key, ([], None))
        ids.append(row["id"])
        merged[key] = (ids, row["ts"] if ts is None else max(ts, row["ts"]))
    for key, (ids, ts) in merged.items():
        keep = ids[0]
        connection.executemany(
            "DELETE FROM events WHERE id = ?", [(other,) for other in ids[1:]]
        )
        existing = connection.execute(
            "SELECT id, ts FROM events WHERE dedupe_key = ?", (key,)
        ).fetchone()
        if existing is None:
            connection.execute(
                "UPDATE events SET ts = ?, dedupe_key = ? WHERE id = ?",
                (ts, key, keep),
            )
        else:
            connection.execute("DELETE FROM events WHERE id = ?", (keep,))
            connection.execute(
                "UPDATE events SET ts = MAX(ts, ?) WHERE id = ?",
                (ts, existing["id"]),
            )


_SCHEMA = (
    """
    CREATE TABLE streams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        streamer TEXT NOT NULL,
        broadcast_id TEXT NOT NULL,
        run INTEGER,
        started_at REAL NOT NULL,
        ended_at REAL,
        end_reason TEXT,
        last_seen_at REAL NOT NULL,
        title TEXT,
        game TEXT,
        UNIQUE (streamer, broadcast_id)
    )
    """,
    "CREATE INDEX idx_streams_streamer_started ON streams (streamer, started_at)",
    "CREATE INDEX idx_streams_started ON streams (started_at)",
    "CREATE INDEX idx_streams_open ON streams (streamer) WHERE ended_at IS NULL",
    """
    CREATE TABLE watch_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        streamer TEXT NOT NULL,
        broadcast_id TEXT,
        reason TEXT NOT NULL DEFAULT 'points',
        run INTEGER NOT NULL,
        started_at REAL NOT NULL,
        ended_at REAL,
        last_seen_at REAL NOT NULL,
        watch_seconds REAL NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX idx_watch_sessions_streamer_started "
    "ON watch_sessions (streamer, started_at)",
    "CREATE INDEX idx_watch_sessions_started ON watch_sessions (started_at)",
    "CREATE INDEX idx_watch_sessions_open ON watch_sessions (streamer) "
    "WHERE ended_at IS NULL",
    """
    CREATE TABLE points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        streamer TEXT NOT NULL,
        ts REAL NOT NULL,
        balance INTEGER,
        delta INTEGER,
        reason TEXT,
        kind TEXT NOT NULL DEFAULT 'earn',
        label TEXT,
        dedupe_key TEXT NOT NULL UNIQUE
    )
    """,
    "CREATE INDEX idx_points_streamer_ts ON points (streamer, ts)",
    "CREATE INDEX idx_points_ts ON points (ts)",
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        streamer TEXT NOT NULL,
        ts REAL NOT NULL,
        type TEXT NOT NULL,
        label TEXT,
        points_delta INTEGER,
        metadata TEXT,
        dedupe_key TEXT NOT NULL UNIQUE
    )
    """,
    "CREATE INDEX idx_events_streamer_ts ON events (streamer, ts)",
    "CREATE INDEX idx_events_type_ts ON events (type, ts)",
    "CREATE INDEX idx_events_ts ON events (ts)",
    """
    CREATE TABLE daily_stats (
        day TEXT NOT NULL,
        streamer TEXT NOT NULL,
        watch_seconds REAL NOT NULL DEFAULT 0,
        watch_sessions INTEGER NOT NULL DEFAULT 0,
        stream_sessions INTEGER NOT NULL DEFAULT 0,
        points_gained INTEGER NOT NULL DEFAULT 0,
        points_spent INTEGER NOT NULL DEFAULT 0,
        streak_count INTEGER NOT NULL DEFAULT 0,
        first_seen REAL,
        last_seen REAL,
        PRIMARY KEY (day, streamer)
    )
    """,
    "CREATE INDEX idx_daily_stats_day ON daily_stats (day)",
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        started_at REAL NOT NULL,
        ended_at REAL,
        last_seen_at REAL NOT NULL,
        version TEXT
    )
    """,
    "CREATE INDEX idx_runs_started ON runs (started_at)",
    # Import position: the next byte of ``segment`` to read.
    """
    CREATE TABLE journal_cursor (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL
    )
    """,
    # Last applied seq per run: a second guard against applying twice.
    """
    CREATE TABLE journal_runs (
        run INTEGER PRIMARY KEY,
        last_seq INTEGER NOT NULL,
        last_at REAL,
        ended INTEGER NOT NULL DEFAULT 0
    )
    """,
    # Counters for /history/health: gaps, damaged lines, skipped segments.
    """
    CREATE TABLE journal_health (
        key TEXT PRIMARY KEY,
        value INTEGER NOT NULL DEFAULT 0
    )
    """,
    # Points messages and spends already counted, pruned by run number.
    """
    CREATE TABLE points_keys (
        msg_key TEXT PRIMARY KEY,
        streamer TEXT NOT NULL,
        run INTEGER NOT NULL
    )
    """,
    "CREATE INDEX idx_points_keys_run ON points_keys (run)",
    """
    CREATE TABLE spend_keys (
        spend_key TEXT PRIMARY KEY,
        streamer TEXT NOT NULL,
        run INTEGER NOT NULL
    )
    """,
    "CREATE INDEX idx_spend_keys_run ON spend_keys (run)",
    # Broadcasts already counted as a stream session.  Never pruned by
    # retention, so a broadcast seen again later is not counted twice.
    """
    CREATE TABLE counted_broadcasts (
        streamer TEXT NOT NULL,
        broadcast_id TEXT NOT NULL,
        day TEXT NOT NULL,
        PRIMARY KEY (streamer, broadcast_id)
    )
    """,
    # A delete's journal write position: that streamer's records before it
    # are ignored.
    """
    CREATE TABLE deleted_streamers (
        streamer TEXT PRIMARY KEY,
        segment TEXT NOT NULL,
        offset INTEGER NOT NULL,
        deleted_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
)

# Added by schema 5; a schema 4 database gains them in place (see
# HistoryStore._initialize_schema), keeping everything it holds.
_SCHEMA_5 = (
    # Claimed drops and quest rewards, one row per claim.  Kept forever,
    # like the daily rollups: there are few, and they are the account's.
    # ``streamer`` is the channel Twitch credited, when known.  ``source``
    # is 'journal', or 'analytics' for a claim imported from the Drops data
    # (see backfill.py), which a journal row of the same claim replaces.
    """
    CREATE TABLE drops (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        streamer TEXT,
        drop_id TEXT NOT NULL,
        name TEXT,
        benefits TEXT,
        campaign TEXT,
        campaign_id TEXT,
        game TEXT,
        quest INTEGER NOT NULL DEFAULT 0,
        minutes_required INTEGER,
        image TEXT,
        source TEXT NOT NULL DEFAULT 'journal',
        dedupe_key TEXT NOT NULL UNIQUE
    )
    """,
    "CREATE INDEX idx_drops_ts ON drops (ts)",
    "CREATE INDEX idx_drops_streamer_ts ON drops (streamer, ts)",
    "CREATE INDEX idx_drops_game_ts ON drops (game, ts)",
    "CREATE INDEX idx_drops_drop_id ON drops (drop_id, game)",
    # Watch time and points per game, credited to the game the stream
    # showed when the miner recorded them.  Kept forever, like daily_stats.
    """
    CREATE TABLE daily_game_stats (
        day TEXT NOT NULL,
        game TEXT NOT NULL,
        streamer TEXT NOT NULL,
        watch_seconds REAL NOT NULL DEFAULT 0,
        points_gained INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, game, streamer)
    )
    """,
    # The claims a streamer delete removed, with what the Drops data import
    # matches claims by (see backfill.py): Twitch can report a claim again
    # (a stale inventory gets "already claimed"), and the Drops data still
    # lists it, neither of which may bring it back.
    """
    CREATE TABLE deleted_drop_keys (
        dedupe_key TEXT PRIMARY KEY,
        drop_id TEXT,
        game TEXT,
        ts REAL,
        source TEXT
    )
    """,
    "CREATE INDEX idx_deleted_drop_keys_drop ON deleted_drop_keys (drop_id, game)",
    "CREATE INDEX idx_daily_game_stats_game ON daily_game_stats (game, day)",
    "CREATE INDEX idx_daily_game_stats_streamer " "ON daily_game_stats (streamer, day)",
    # A broadcast seen live again after it went offline is one stream; the
    # times it was offline in between, as a JSON list of [offline at, live
    # again at] (the newest STREAM_GAPS_KEPT), so points earned then get no
    # game (JournalImporter._stream_game).
    "ALTER TABLE streams ADD COLUMN offline_gaps TEXT",
)
# How many offline gaps a stream keeps (see _SCHEMA_5).
STREAM_GAPS_KEPT = 20

# meta key: when a schema 4 database gained the game totals.  Watch time and
# points before it have no game.
META_GAMES_SINCE = "games_since"
# meta key: how many deleted claims saved beside the journal the database
# holds (JournalImporter.restore_deleted_drops).
META_DELETED_DROPS = "deleted_drops_restored"


class HistorySchemaError(RuntimeError):
    """The database was written by a different build than this one."""


class HistorySchemaTooNewError(RuntimeError):
    """The database was written by a newer build than this one.

    Not a ``HistorySchemaError``: such a database is never moved aside or
    changed.  Its journal was imported and removed, so a rebuild here would
    lose its History, and the newer build can still use it.  History stays
    off instead; the journal keeps what it can't import until then."""

    def __init__(self, path, version):
        super(HistorySchemaTooNewError, self).__init__(
            f"History database {path} was written by a newer version of the "
            f"miner (schema {version}; this version uses "
            f"{HISTORY_SCHEMA_VERSION}); History is off and the database is "
            "left unchanged"
        )
        self.version = version


class HistorySchemaUnknownError(RuntimeError):
    """The database's schema version couldn't be read.

    Not treated as corruption: the file may be a newer build's database, so
    it is never moved aside or changed while its version is unknown.  History
    retries until the version can be read."""

    def __init__(self, path, error):
        super(HistorySchemaUnknownError, self).__init__(
            f"Unable to read the schema version of History database {path} "
            f"({error}); it is left unchanged until the version can be read. "
            "If the file is damaged, move it and its -wal and -shm files "
            "aside, and History starts a new database"
        )


def _no_checkpoint_on_close(connection):
    """Close ``connection`` without copying its database's -wal file into
    the database (Python 3.12+; older ones may still checkpoint)."""

    flag = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
    setconfig = getattr(connection, "setconfig", None)
    if flag is None or setconfig is None:
        return
    try:
        setconfig(flag, True)
    except sqlite3.Error:
        pass


# A session listed for a window started in it or was still going in it, so a
# watch or broadcast that began before midnight is listed for today too.  Takes
# the window end (see _window_end) and then the window start twice.
_OVERLAPS_WINDOW = (
    "(started_at < ? AND (started_at >= ? OR ended_at IS NULL OR ended_at >= ?))"
)


# Milestone confirmations only feed the live streak badge.  The WATCH_STREAK
# points event already says the streak happened, so event lists that read
# every type leave them out rather than list the streak twice.
_LISTED_EVENT_TYPES = "type <> 'watch_streak_confirmed'"
# How many watch streaks a drill-down's Streak history lists.
_DETAIL_STREAK_LIMIT = 20


def _window_end(now):
    """End of today: rows dated later (the clock went back) are left out,
    as the daily chart leaves out their days."""

    return day_start(utc_day(now)) + SECONDS_PER_DAY


def _reported_name(stored, streamer):
    """The name a panel reports a row stored under ``stored`` as: the
    cleaned name of the panel's Streamer filter (``streamer``), or without
    one ``clean_streamer(stored)``, so every panel names a streamer the
    same way whatever spelling an earlier build stored.  A row without a
    channel (a drop whose channel isn't known) keeps None."""

    if streamer is not None:
        return streamer
    return None if stored is None else clean_streamer(stored)


def _streamer_in(names):
    """``streamer IN (?, ...)`` with one placeholder per name in ``names``
    (``HistoryStore._filter_names``); the names are bound, never written
    into the SQL."""

    return f"streamer IN ({', '.join('?' for _ in names)})"


class HistoryStore(object):
    """Small, thread-safe SQLite history store.

    Writes go through :meth:`transaction`, serialized by a process-local
    lock.  Read methods open a read-only connection, so Flask request threads
    never share a connection with the importer.  WAL mode lets readers run
    while the importer writes.

    ``active_run`` is the journal run the miner in this process is writing,
    if any: its open streams show as live however old their newest record.
    """

    def __init__(self, path):
        self.path = os.fspath(path)
        self.ready = False
        self.active_run = None
        self._write_lock = threading.RLock()
        self._wal_warning_logged = False

    # -- connections -------------------------------------------------------
    @contextmanager
    def _write_connection(self, wal=True, create=True):
        # ``wal=False``: the schema check, which must change nothing before
        # it has read the version (switching to WAL rewrites the header).
        # ``create=False``: a missing file raises ``FileNotFoundError``
        # instead of being created empty (``transaction``).
        with self._write_lock:
            if create:
                connection = sqlite3.connect(self.path, timeout=5.0)
            else:
                uri = Path(os.path.abspath(self.path)).as_uri() + "?mode=rw"
                try:
                    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
                except sqlite3.OperationalError as error:
                    if os.path.exists(self.path):
                        raise
                    raise FileNotFoundError(
                        errno.ENOENT, os.strerror(errno.ENOENT), self.path
                    ) from error
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute("PRAGMA synchronous=NORMAL")
                mode = (
                    connection.execute("PRAGMA journal_mode=WAL").fetchone()
                    if wal
                    else None
                )
                if (
                    mode is not None
                    and str(mode[0]).lower() != "wal"
                    and not self._wal_warning_logged
                ):
                    self._wal_warning_logged = True
                    logger.warning(
                        "History database %s could not enable SQLite WAL mode "
                        "(got %r); history will continue with SQLite locking",
                        self.path,
                        mode[0],
                    )
                yield connection
                connection.commit()
            except BaseException:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                raise
            finally:
                connection.close()

    @contextmanager
    def transaction(self):
        """One write transaction: everything in it commits or nothing does.

        The version is read first, before a write connection opens: nothing
        is written to a database a newer build has upgraded since it was
        opened (``check_version`` raises), and a database file that was moved
        aside or deleted is not created again here, empty.  The version is
        read again once ``BEGIN IMMEDIATE`` holds the write lock, so an
        upgrade made between the first read and the lock also raises
        ``HistorySchemaTooNewError`` before anything is written."""

        with self._write_lock:
            # A symlink whose target is gone counts as missing.
            if self.check_version() is None and not os.path.exists(self.path):
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), self.path
                )
            # ``wal=False``: switching to WAL rewrites the header before the
            # version below is read again.  WAL mode is stored in the file,
            # and ``initialize`` already switched it (``_use_wal``).
            with self._write_connection(wal=False, create=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version > HISTORY_SCHEMA_VERSION:
                    # Became newer since the check above (another process), as
                    # in _initialize_schema: leave its -wal alone on close.
                    _no_checkpoint_on_close(connection)
                    raise HistorySchemaTooNewError(self.path, version)
                yield connection

    @contextmanager
    def _read_connection(self):
        if not self.exists():
            raise FileNotFoundError(self.path)
        uri = Path(self.path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            # One read transaction, so every query of a request sees the same
            # snapshot even while the importer commits.
            connection.execute("BEGIN")
            yield connection
        finally:
            connection.close()

    def exists(self):
        return os.path.isfile(self.path)

    # -- lifecycle ---------------------------------------------------------
    @staticmethod
    def _is_corruption(error):
        message = str(error).lower()
        return any(
            marker in message
            for marker in (
                "file is not a database",
                "database disk image is malformed",
                "file is encrypted",
            )
        )

    def _backup_database(self):
        """Move an unusable database aside so it can be rebuilt safely.

        The version is read again first: a database another process has
        upgraded since it was found unusable, or whose version can't be read,
        is not moved (``check_version`` raises)."""

        self.check_version()
        base = f"{self.path}.bak-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
        backup = base
        suffix = 1
        while any(
            os.path.exists(backup + extension)
            for extension in ("", "-wal", "-shm", "-journal")
        ):
            backup = f"{base}-{suffix}"
            suffix += 1
        for extension in ("", "-wal", "-shm", "-journal"):
            source = self.path + extension
            if os.path.exists(source):
                os.replace(source, backup + extension)
        logger.warning(
            "History database %s could not be used; moved it to %s and rebuilding",
            self.path,
            backup,
        )
        return backup

    def _stored_version(self):
        """The database's schema version, read without changing anything:
        from the file's header, or, while a ``-wal`` file holds changes the
        header may not show yet, through a read-only connection (which only
        touches SQLite's ``-shm`` index).  None when there is no SQLite file
        to read; raises ``OSError`` or ``sqlite3.Error`` when the version
        can't be read, so nothing opens the file for writing until it is
        known."""

        try:
            with open(self.path, "rb") as handle:
                header = handle.read(100)
        except FileNotFoundError:
            return None
        if len(header) < 100 or not header.startswith(b"SQLite format 3\x00"):
            return None
        version = int.from_bytes(header[60:64], "big", signed=True)
        if version > HISTORY_SCHEMA_VERSION:
            return version
        # SQLite may name the -wal after the file a symlink points to.
        resolved = Path(self.path).resolve()
        wal_size = 0
        for wal in {self.path + "-wal", str(resolved) + "-wal"}:
            try:
                wal_size = max(wal_size, os.path.getsize(wal))
            except FileNotFoundError:
                pass
        if wal_size > 0:
            uri = resolved.as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            finally:
                connection.close()
        return version

    def check_version(self):
        """Raise ``HistorySchemaTooNewError`` when a newer build wrote the
        database, or ``HistorySchemaUnknownError`` when its version can't be
        read; changes nothing.  Returns the version (None: no SQLite file)."""

        try:
            version = self._stored_version()
        except (OSError, sqlite3.Error) as error:
            raise HistorySchemaUnknownError(self.path, error) from error
        if version is not None and version > HISTORY_SCHEMA_VERSION:
            raise HistorySchemaTooNewError(self.path, version)
        return version

    def _initialize_schema(self):
        # Checked before a write connection opens: opening one could switch
        # the file to WAL mode or checkpoint its -wal file.
        self.check_version()
        with self._write_connection(wal=False) as connection:
            # One transaction, so an interrupted creation leaves nothing
            # half-made behind (sqlite3 does not open one for DDL itself).
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > HISTORY_SCHEMA_VERSION:
                # Became newer since the check above (another process): the
                # write lock held since BEGIN kept it as it is, and closing
                # leaves its -wal alone where SQLite allows.
                _no_checkpoint_on_close(connection)
                raise HistorySchemaTooNewError(self.path, version)
            if version == HISTORY_SCHEMA_VERSION:
                _merge_watch_streak_confirmations(connection)
                return
            if version == 4:
                # The journal segments History imported are gone, so a
                # rebuild would lose what this database holds: add the new
                # tables instead.
                for statement in _SCHEMA_5:
                    connection.execute(statement)
                connection.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (META_GAMES_SINCE, repr(float(time.time()))),
                )
                connection.execute(f"PRAGMA user_version={HISTORY_SCHEMA_VERSION}")
                return
            if version != 0:
                raise HistorySchemaError(
                    f"History database {self.path} uses schema version {version}; "
                    f"this build uses {HISTORY_SCHEMA_VERSION}"
                )
            for statement in _SCHEMA + _SCHEMA_5:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={HISTORY_SCHEMA_VERSION}")

    def initialize(self):
        """Create or rebuild the database, then mark it readable."""

        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            try:
                self._initialize_schema()
            except HistorySchemaError as error:
                logger.warning("%s; rebuilding the derived database", error)
                self._backup_database()
                self._initialize_schema()
            except sqlite3.DatabaseError as error:
                if not self._is_corruption(error):
                    raise
                logger.warning(
                    "History database %s is corrupt (%s); rebuilding the derived database",
                    self.path,
                    error,
                )
                self._backup_database()
                self._initialize_schema()
            self._use_wal()
            self.ready = True

    def _use_wal(self):
        # The schema check opened its connection without switching to WAL.
        with self._write_connection():
            pass

    def recover_if_corrupt(self, error):
        """Rebuild the database after a corruption error seen while running.

        Returns True when the file was moved aside and recreated; the importer
        then reads the journal again from the start.
        """

        if not isinstance(error, sqlite3.DatabaseError) or not self._is_corruption(
            error
        ):
            return False
        with self._write_lock:
            # A newer build may have upgraded the file since it was opened:
            # such a database, or one whose version can't be read, is never
            # moved aside (this raises instead).
            try:
                self.check_version()
            except HistorySchemaTooNewError:
                self.ready = False
                raise
            logger.warning(
                "History database %s is corrupt (%s); rebuilding the derived database",
                self.path,
                error,
            )
            self.ready = False
            self._backup_database()
            self._initialize_schema()
            self._use_wal()
            self.ready = True
        return True

    # -- maintenance ---------------------------------------------------------
    def apply_retention(self, now=None, retention_days=DEFAULT_RETENTION_DAYS):
        """Prune raw rows while keeping the daily rollups forever.

        Deduplication keys are pruned by run number (importer), and
        ``counted_broadcasts`` is never pruned, so retention cannot make
        anything count twice.
        """

        if not retention_days or retention_days <= 0:
            return {}
        cutoff = float(now or time.time()) - (float(retention_days) * SECONDS_PER_DAY)
        counts = {}
        with self.transaction() as connection:
            for name, statement in (
                ("points", "DELETE FROM points WHERE ts < ?"),
                ("events", "DELETE FROM events WHERE ts < ?"),
                (
                    "watch_sessions",
                    "DELETE FROM watch_sessions "
                    "WHERE ended_at IS NOT NULL AND ended_at < ?",
                ),
                (
                    "streams",
                    # Kept until it was noticed offline too (last_seen_at, see
                    # JournalImporter._apply_offline): points earned until
                    # then still get its game.
                    "DELETE FROM streams WHERE ended_at IS NOT NULL "
                    "AND MAX(ended_at, last_seen_at) < ?",
                ),
                (
                    "runs",
                    "DELETE FROM runs WHERE ended_at IS NOT NULL AND ended_at < ?",
                ),
            ):
                cursor = connection.execute(statement, (cutoff,))
                counts[name] = max(0, cursor.rowcount)
        return counts

    def delete_streamer(
        self, streamer, segment, offset, deleted_at=None, connection=None
    ):
        """Delete one streamer's rows; its journal records before
        ``(segment, offset)`` (the journal's end at the time) stay ignored.

        ``connection`` is a write transaction the caller already holds
        (see ``transaction``); without one, a transaction is opened here."""

        streamer = clean_streamer(streamer)
        if not streamer:
            return {}
        if connection is None:
            with self.transaction() as connection:
                return self._delete_streamer_rows(
                    connection, streamer, segment, offset, deleted_at
                )
        return self._delete_streamer_rows(
            connection, streamer, segment, offset, deleted_at
        )

    @staticmethod
    def drop_claims_of(streamer, connection):
        """The claims credited to ``streamer``, as ``(key, drop_id, game, ts,
        source)``: what ``delete_streamer`` removes and records as deleted,
        saved with the delete's cutoff (``JournalImporter.save_delete``)."""

        streamer = clean_streamer(streamer)
        if not streamer:
            return []
        names = HistoryStore._stored_names(connection, streamer)
        placeholders = ", ".join("?" for _ in names)
        return [
            (row[0], row[1], row[2], row[3], row[4])
            for row in connection.execute(
                f"""
                SELECT dedupe_key, drop_id, game, ts, source FROM drops
                WHERE streamer IN ({placeholders}) ORDER BY id
                """,
                names,
            )
        ]

    @staticmethod
    def _stored_names(connection, streamer, tables=_STREAMER_TABLES):
        """The names ``streamer``'s rows are stored under in ``tables``:
        ``streamer`` itself, and any spelling ``clean_streamer`` turns into
        it.  Every writer stores the cleaned name, but rows an earlier build
        stored otherwise are listed under it (``all_streamers``), so a
        delete must match them too, and a drill-down shows them.  Compared
        in Python: SQLite's TRIM and LOWER don't handle what ``str.strip``
        and ``str.lower`` do beyond ASCII, so the names can't be matched in
        SQL.

        This reads every name each table holds (``_table_names``).  A delete
        (rare) reads all of ``_STREAMER_TABLES``, the key tables included,
        which have no index on ``streamer`` and so are read in full.  A
        drill-down (``streamer_detail``) runs once per open and per refresh
        of one streamer's panel, every 60 seconds while it is open, so here
        it reads only the tables it shows that are indexed by ``streamer``
        (``_DETAIL_NAME_TABLES``): one index seek per name each.  It still
        reads ``daily_stats`` in full, one ``GROUP BY`` pass per open and
        refresh (``_detail_names``), as ``streamers()`` does for the list.
        The other panels' Streamer filter (``_filter_names``) refreshes every
        minute too, so it reads only the indexed tables each panel shows,
        and ``daily_stats``'s names only from the window's days."""

        names = {streamer}
        for table in tables:
            for name in HistoryStore._table_names(connection, table):
                if clean_streamer(name) == streamer:
                    names.add(name)
        return sorted(names, key=str)

    @staticmethod
    def _filter_names(connection, streamer, tables, daily_since=None):
        """The stored names a panel's Streamer filter matches (see
        ``_stored_names``), or None when there is no filter.

        ``streamer`` is the cleaned name.  ``tables`` are the tables in
        ``_STREAMER_INDEXED_TABLES`` the panel reads, one index seek per
        name each.  ``daily_stats`` has no index that starts with
        ``streamer``, so a panel reading it passes ``daily_since``, the
        window's first day: its names come from the window's days only (the
        ``day`` index), the rows the panel reads anyway."""

        if streamer is None:
            return None
        if not streamer:
            # A name of spaces only is nobody's: don't gather those.
            return [streamer]
        names = set(HistoryStore._stored_names(connection, streamer, tables))
        if daily_since is not None:
            for row in connection.execute(
                "SELECT DISTINCT streamer FROM daily_stats WHERE day >= ?",
                (daily_since,),
            ):
                if clean_streamer(row[0]) == streamer:
                    names.add(row[0])
        return sorted(names, key=str)

    @staticmethod
    def _table_names(connection, table):
        """Every streamer name ``table`` holds.  For a table indexed by
        ``streamer`` first (``_STREAMER_INDEXED_TABLES``) each name is one
        seek for the next larger name, so the cost grows with the number
        of names, not of rows; any other table is read in full."""

        if table in _STREAMER_INDEXED_TABLES:
            query = f"""
                WITH RECURSIVE names(streamer) AS (
                    SELECT MIN(streamer) FROM {table}
                    UNION ALL
                    SELECT (SELECT MIN(streamer) FROM {table}
                            WHERE streamer > names.streamer)
                    FROM names WHERE names.streamer IS NOT NULL
                )
                SELECT streamer FROM names WHERE streamer IS NOT NULL
                """
        else:
            query = f"SELECT DISTINCT streamer FROM {table} WHERE streamer IS NOT NULL"
        return [row[0] for row in connection.execute(query)]

    @staticmethod
    def _delete_streamer_rows(connection, streamer, segment, offset, deleted_at):
        counts = {}
        names = HistoryStore._stored_names(connection, streamer)
        matches = f"streamer IN ({', '.join('?' for _ in names)})"
        connection.execute(
            f"""
            INSERT OR IGNORE INTO deleted_drop_keys (dedupe_key, drop_id, game,
                                                     ts, source)
            SELECT dedupe_key, drop_id, game, ts, source FROM drops
            WHERE {matches}
            """,
            names,
        )
        for table in _STREAMER_TABLES:
            cursor = connection.execute(f"DELETE FROM {table} WHERE {matches}", names)
            counts[table] = max(0, cursor.rowcount)
        HistoryStore._record_delete(connection, streamer, segment, offset, deleted_at)
        return {table: count for table, count in counts.items() if count}

    def record_delete(self, streamer, segment, offset, deleted_at=None):
        """Record a delete cutoff without deleting rows (see
        ``JournalImporter.apply_saved_deletes``)."""

        streamer = clean_streamer(streamer)
        if not streamer:
            return
        with self.transaction() as connection:
            self._record_delete(connection, streamer, segment, offset, deleted_at)

    @staticmethod
    def _record_delete(connection, streamer, segment, offset, deleted_at):
        existing = connection.execute(
            "SELECT segment, offset FROM deleted_streamers WHERE streamer = ?",
            (streamer,),
        ).fetchone()
        position = (str(segment or ""), int(offset or 0))
        if existing is not None:
            position = max(position, (existing["segment"], existing["offset"]))
        connection.execute(
            """
            INSERT INTO deleted_streamers (streamer, segment, offset, deleted_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(streamer) DO UPDATE SET
                segment = excluded.segment,
                offset = excluded.offset,
                deleted_at = excluded.deleted_at
            """,
            (streamer, position[0], position[1], float(deleted_at or time.time())),
        )

    def journal_status(self):
        with self._read_connection() as connection:
            cursor = connection.execute(
                "SELECT segment, offset FROM journal_cursor WHERE id = 1"
            ).fetchone()
            health = {
                row["key"]: row["value"]
                for row in connection.execute("SELECT key, value FROM journal_health")
            }
        return {
            "cursor": dict(cursor) if cursor is not None else None,
            "gaps": int(health.get("gaps", 0)),
            "damaged_lines": int(health.get("damaged_lines", 0)),
            "skipped_segments": int(health.get("skipped_segments", 0)),
            "missing_segments": int(health.get("missing_segments", 0)),
        }

    # -- activity ------------------------------------------------------------
    def _live_runs(self, connection, now):
        """Runs whose open rows count as current: this process's run, and
        any other unended run whose newest record is recent."""

        runs = {
            row["run"]
            for row in connection.execute(
                "SELECT run FROM journal_runs WHERE ended = 0 AND last_at >= ?",
                (float(now) - SESSION_GAP_SECONDS,),
            )
        }
        if self.active_run is not None:
            runs.add(int(self.active_run))
        return runs

    @staticmethod
    def _active_watches(connection, now):
        return {
            row["streamer"]: dict(row)
            for row in connection.execute(
                """
                SELECT streamer, id, reason, started_at, last_seen_at,
                       watch_seconds, broadcast_id
                FROM watch_sessions
                WHERE ended_at IS NULL AND last_seen_at >= ?
                """,
                (float(now) - SESSION_GAP_SECONDS,),
            )
        }

    def _live_streams(self, connection, now):
        live_runs = self._live_runs(connection, now)
        return {row["streamer"]: dict(row) for row in connection.execute("""
                SELECT streamer, id, run, broadcast_id, started_at, last_seen_at,
                       title, game
                FROM streams WHERE ended_at IS NULL
                """) if row["run"] in live_runs}

    # -- queries ---------------------------------------------------------------
    def overview(self, days=30, now=None):
        now = float(now or time.time())
        today = utc_day(now)
        cutoff_day = first_window_day(now, days)
        totals = """
            SELECT COALESCE(SUM(points_gained), 0) AS points_gained,
                   COALESCE(SUM(points_spent), 0) AS points_spent,
                   COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                   COALESCE(SUM(streak_count), 0) AS streak_count
            FROM daily_stats
        """
        with self._read_connection() as connection:
            window = connection.execute(
                totals + " WHERE day >= ? AND day <= ?", (cutoff_day, today)
            ).fetchone()
            today_row = connection.execute(
                totals + " WHERE day = ?", (today,)
            ).fetchone()
            lifetime = connection.execute("""
                SELECT COALESCE(SUM(points_gained), 0) AS points_gained,
                       COALESCE(SUM(points_spent), 0) AS points_spent,
                       COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                       COALESCE(SUM(streak_count), 0) AS streak_count,
                       MIN(day) AS first_day,
                       MAX(day) AS last_day
                FROM daily_stats
                """).fetchone()
            counts = self._streamer_counts(connection, cutoff_day, today)
            active_watch = len(self._active_watches(connection, now))
            live_streams = len(self._live_streams(connection, now))
            last_point = connection.execute("SELECT MAX(ts) FROM points").fetchone()[0]
            last_watch = connection.execute(
                "SELECT MAX(last_seen_at) FROM watch_sessions"
            ).fetchone()[0]
            window_start = day_start(cutoff_day)
            window_end = _window_end(now)
            drop_counts = {
                "window": self._drop_count(connection, window_start, window_end),
                "today": self._drop_count(connection, day_start(today), window_end),
                "lifetime": self._drop_count(connection, None, None),
            }
            games_since = self._games_since(connection)
            imported_before = connection.execute("""
                SELECT boundary.value FROM meta AS boundary
                JOIN meta AS imported ON imported.key = 'backfill_imported'
                WHERE boundary.key = 'backfill_boundary' AND imported.value = '1'
                """).fetchone()
            live_runs = self._live_runs(connection, now)
            current_run = None
            if live_runs:
                placeholders = ",".join("?" for _ in live_runs)
                current_run = connection.execute(
                    f"""
                    SELECT * FROM runs WHERE ended_at IS NULL
                      AND id IN ({placeholders})
                    ORDER BY id DESC LIMIT 1
                    """,
                    tuple(live_runs),
                ).fetchone()
        return {
            "generated_at": now,
            "days": int(days),
            "since_day": cutoff_day,
            "today": dict(
                today_row, streamers=counts["today"], drops=drop_counts["today"]
            ),
            "window": dict(
                window, streamers=counts["window"], drops=drop_counts["window"]
            ),
            "lifetime": dict(
                lifetime,
                streamers=counts["lifetime"],
                drops=drop_counts["lifetime"],
            ),
            # Watch time and points before this have no game; None when they
            # never lacked one.
            "games_since": games_since,
            "active_watch_sessions": int(active_watch),
            "live_streams": int(live_streams),
            "last_point_at": last_point,
            "last_watch_at": last_watch,
            "current_run": dict(current_run) if current_run is not None else None,
            # Days before this were imported from the analytics JSON:
            # points and predictions only.
            "imported_before": (
                _float_or_none(imported_before[0])
                if imported_before is not None
                else None
            ),
        }

    @staticmethod
    def _streamer_counts(connection, first_day, today):
        """How many streamers have daily totals in the window (``first_day``
        to ``today``), today and ever, each counted once by the name
        ``clean_streamer`` makes, as the Streamers list lists them: one pass
        over ``daily_stats``, with the names compared in Python (see
        ``_stored_names``).  A name that cleans to "" is nobody's and isn't
        counted, as ``all_streamers`` doesn't list it."""

        window, on_today, lifetime = set(), set(), set()
        for row in connection.execute(
            """
            SELECT streamer,
                   MAX(day >= ? AND day <= ?) AS in_window,
                   MAX(day = ?) AS on_today
            FROM daily_stats GROUP BY streamer
            """,
            (first_day, today, today),
        ):
            streamer = clean_streamer(row["streamer"])
            if not streamer:
                continue
            lifetime.add(streamer)
            if row["in_window"]:
                window.add(streamer)
            if row["on_today"]:
                on_today.add(streamer)
        return {
            "window": len(window),
            "today": len(on_today),
            "lifetime": len(lifetime),
        }

    @staticmethod
    def _games_since(connection):
        """When watch time and points started having a game, or None.

        The later of when this database gained game totals (a database made
        before History recorded games) and where the imported analytics data
        ends (it has points without a game).
        """

        times = [
            _float_or_none(row[0])
            for row in connection.execute(
                """
                SELECT value FROM meta WHERE key = ?
                UNION ALL
                SELECT boundary.value FROM meta AS boundary
                JOIN meta AS imported ON imported.key = 'backfill_imported'
                WHERE boundary.key = 'backfill_boundary' AND imported.value = '1'
                """,
                (META_GAMES_SINCE,),
            ).fetchall()
        ]
        times = [value for value in times if value is not None]
        return max(times) if times else None

    @staticmethod
    def _drop_count(connection, start, end, streamer=None):
        """Claims from ``start`` until ``end`` (None: no limit)."""

        return int(
            connection.execute(
                """
                SELECT COUNT(*) FROM drops
                WHERE (? IS NULL OR ts >= ?) AND (? IS NULL OR ts < ?)
                  AND (? IS NULL OR streamer = ?)
                """,
                (start, start, end, end, streamer, streamer),
            ).fetchone()[0]
            or 0
        )

    def streamers(self, days=30, now=None, connection=None):
        """Per-streamer totals; ``connection`` reads within a caller's snapshot.

        One item per streamer, under the name ``clean_streamer`` makes: rows
        an earlier build stored under another spelling ("Alice", " alice ")
        are merged into it, as ``all_streamers`` lists them, so an item is
        what the drill-down (``streamer_detail``) reports as its ``summary``
        for the same window.  A stored name that cleans to "" (spaces only)
        is nobody's and isn't listed, as in ``all_streamers``.  The list
        refreshes every minute, so the names are merged in Python from one
        grouped pass per table, never a query per streamer; the stream
        history and streak claims of the streamers live now are read under
        every spelling ``streams`` and ``events`` hold (``_table_names``, one
        index seek per name).  ``lifetime`` is empty for a streamer with no
        daily totals at all.  Newest ``last_seen`` in the window first, then
        by name; the streamers live or watched now without a day in the
        window last, by name."""

        now = float(now or time.time())
        cutoff_day = first_window_day(now, days)
        reading = (
            nullcontext(connection)
            if connection is not None
            else self._read_connection()
        )
        with reading as connection:
            window_rows = connection.execute(
                """
                SELECT streamer,
                       COALESCE(SUM(points_gained), 0) AS points_gained,
                       COALESCE(SUM(points_spent), 0) AS points_spent,
                       COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                       COALESCE(SUM(watch_sessions), 0) AS watch_sessions,
                       COALESCE(SUM(stream_sessions), 0) AS stream_sessions,
                       COALESCE(SUM(streak_count), 0) AS streak_count,
                       MIN(first_seen) AS first_seen,
                       MAX(last_seen) AS last_seen
                FROM daily_stats WHERE day >= ? AND day <= ?
                GROUP BY streamer
                """,
                # Days after today (the clock went back) are not in the
                # daily chart either.
                (cutoff_day, utc_day(now)),
            ).fetchall()
            lifetime_rows = connection.execute("""
                SELECT streamer,
                       COALESCE(SUM(points_gained), 0) AS points_gained,
                       COALESCE(SUM(points_spent), 0) AS points_spent,
                       COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                       COALESCE(SUM(streak_count), 0) AS streak_count
                FROM daily_stats GROUP BY streamer
                """).fetchall()
            active_watch = self._active_watches(connection, now)
            live_streams = self._live_streams(connection, now)
            last_streak: dict[str, Any] = {}
            for row in connection.execute("""
                    SELECT streamer, MAX(ts) AS ts FROM events
                    WHERE type = 'watch_streak' GROUP BY streamer
                    """):
                name = clean_streamer(row["streamer"])
                if row["ts"] is not None and (
                    last_streak.get(name) is None or row["ts"] > last_streak[name]
                ):
                    last_streak[name] = row["ts"]
            live = {clean_streamer(name) for name in live_streams} - {""}
            stream_history: dict[str, list[dict[str, Any]]] = {}
            streak_claims: dict[str, list[tuple[float, Any]]] = {}
            if live:
                # One stream history and one set of claims per streamer
                # across their spellings, as in the drill-down, so a
                # broadcast stored under another spelling still joins the
                # logical stream.
                names = [
                    name
                    for name in self._table_names(connection, "streams")
                    if clean_streamer(name) in live
                ]
                for row in connection.execute(
                    f"""
                    SELECT streamer, broadcast_id, started_at, ended_at, end_reason
                    FROM streams WHERE {_streamer_in(names)}
                    ORDER BY started_at, id
                    """,
                    names,
                ):
                    stream_history.setdefault(
                        clean_streamer(row["streamer"]), []
                    ).append(dict(row))
                names = [
                    name
                    for name in self._table_names(connection, "events")
                    if clean_streamer(name) in live
                ]
                if names:
                    for row in connection.execute(
                        f"""
                        SELECT streamer, ts, metadata FROM events
                        WHERE type IN ('watch_streak', 'watch_streak_confirmed')
                          AND {_streamer_in(names)}
                        """,
                        names,
                    ):
                        streak_claims.setdefault(
                            clean_streamer(row["streamer"]), []
                        ).append(
                            (float(row["ts"]), _metadata_broadcast_id(row["metadata"]))
                        )

        def empty(streamer):
            return {
                "streamer": streamer,
                "points_gained": 0,
                "points_spent": 0,
                "watch_seconds": 0.0,
                "watch_sessions": 0,
                "stream_sessions": 0,
                "streak_count": 0,
                "first_seen": None,
                "last_seen": None,
            }

        merged: dict[str, dict[str, Any]] = {}
        for row in window_rows:
            streamer = clean_streamer(row["streamer"])
            if not streamer:
                continue
            item = merged.setdefault(streamer, empty(streamer))
            for key in (
                "points_gained",
                "points_spent",
                "watch_sessions",
                "stream_sessions",
                "streak_count",
            ):
                item[key] += int(row[key] or 0)
            item["watch_seconds"] += float(row["watch_seconds"] or 0.0)
            if row["first_seen"] is not None and (
                item["first_seen"] is None or row["first_seen"] < item["first_seen"]
            ):
                item["first_seen"] = row["first_seen"]
            if row["last_seen"] is not None and (
                item["last_seen"] is None or row["last_seen"] > item["last_seen"]
            ):
                item["last_seen"] = row["last_seen"]
        lifetime: dict[str, dict[str, Any]] = {}
        for row in lifetime_rows:
            streamer = clean_streamer(row["streamer"])
            if not streamer:
                continue
            totals = lifetime.setdefault(
                streamer,
                {
                    "streamer": streamer,
                    "points_gained": 0,
                    "points_spent": 0,
                    "watch_seconds": 0.0,
                    "streak_count": 0,
                },
            )
            totals["points_gained"] += int(row["points_gained"] or 0)
            totals["points_spent"] += int(row["points_spent"] or 0)
            totals["watch_seconds"] += float(row["watch_seconds"] or 0.0)
            totals["streak_count"] += int(row["streak_count"] or 0)
        # The stored names of each streamer's open watch session and live
        # stream, for _current_of.
        spellings: dict[str, set[Any]] = {}
        for name in set(live_streams) | set(active_watch):
            streamer = clean_streamer(name)
            if streamer:
                spellings.setdefault(streamer, set()).add(name)
        # Newest last seen in the window first (as the window's rows had it,
        # before the open sessions move it up).
        rows = sorted(
            merged.values(),
            key=lambda item: (
                item["last_seen"] is None,
                -(item["last_seen"] or 0.0),
                item["streamer"],
            ),
        )
        # A streamer live or watched now belongs in the list even without
        # activity in the window, such as a broadcast that started yesterday.
        rows.extend(
            empty(streamer) for streamer in sorted(set(spellings) - set(merged))
        )
        result = []
        for item in rows:
            streamer = item["streamer"]
            names = sorted(spellings.get(streamer, ()), key=str)
            item["lifetime"] = dict(lifetime.get(streamer, {}))
            item["active_watch"] = self._current_of(active_watch, streamer, names)
            item["live_stream"] = self._current_of(live_streams, streamer, names)
            item["last_streak_at"] = last_streak.get(streamer)
            item["live_streak_at"] = None
            if item["live_stream"] is not None:
                item["live_streak_at"] = _live_streak_at(
                    item["live_stream"],
                    stream_history.get(streamer),
                    streak_claims.get(streamer, ()),
                )
            _observe_current(item)
            result.append(item)
        return result

    def all_streamers(self):
        """Every streamer with any History row, whatever its age.

        The tables read are those a delete clears except the dedupe key
        tables (``_STREAMER_LAST_SEEN``; see ``_STREAMER_KEY_TABLES`` for why
        a streamer with key rows is still listed), so a streamer listed here
        is one ``delete_streamer`` has rows to remove for, and one it has
        removed is not listed.  Names are listed as ``clean_streamer`` makes
        them, which is what ``delete_streamer`` matches: rows an earlier
        build stored under another spelling are listed under it.
        ``last_seen`` is the newest time any of them records (the start of
        the newest day for a table that keeps only days), or None when none
        records a time.  Newest first; streamers with no time last, by
        name."""

        seen: dict[str, float | None] = {}
        with self._read_connection() as connection:
            for table, time_column, day_column in _STREAMER_LAST_SEEN:
                columns = ", ".join(
                    column or "NULL" for column in (time_column, day_column)
                )
                query = f"""
                    SELECT streamer, {columns} FROM {table}
                    WHERE streamer IS NOT NULL AND streamer != ''
                    GROUP BY streamer
                    """
                for row in connection.execute(query):
                    streamer = clean_streamer(row[0])
                    if not streamer:
                        continue
                    times = [seen.get(streamer)]
                    if isinstance(row[1], (int, float)):
                        times.append(float(row[1]))
                    if row[2]:
                        try:
                            times.append(day_start(row[2]))
                        except (TypeError, ValueError):
                            pass
                    times = [value for value in times if value is not None]
                    # The line above dropped the Nones.
                    seen[streamer] = max(cast(list[float], times)) if times else None
        return [
            {"streamer": streamer, "last_seen": last_seen}
            for streamer, last_seen in sorted(
                seen.items(),
                key=lambda item: (
                    item[1] is None,
                    -(item[1] or 0.0),
                    item[0],
                ),
            )
        ]

    @staticmethod
    def _detail_names(connection, streamer):
        """The names a drill-down reads ``streamer``'s rows under (see
        ``_stored_names``), and their all-time totals.

        ``daily_stats`` is keyed by ``(day, streamer)`` and has no index
        that starts with ``streamer``, so its names can't be read one seek
        each.  Its names come from the one pass over it, grouped by
        streamer, that the all-time totals need anyway (``streamers()``
        makes the same pass on every refresh of the list).  The other
        tables can't stand in for it: it is never pruned, while they are
        (``apply_retention``)."""

        lifetime = {
            "streamer": streamer,
            "points_gained": 0,
            "points_spent": 0,
            "watch_seconds": 0.0,
            "streak_count": 0,
        }
        if streamer:
            names = set(
                HistoryStore._stored_names(connection, streamer, _DETAIL_NAME_TABLES)
            )
        else:
            # A name of spaces only is nobody's: don't gather those.
            names = {streamer}
        for row in connection.execute("""
                SELECT streamer,
                       COALESCE(SUM(points_gained), 0) AS points_gained,
                       COALESCE(SUM(points_spent), 0) AS points_spent,
                       COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                       COALESCE(SUM(streak_count), 0) AS streak_count
                FROM daily_stats GROUP BY streamer
                """):
            name = row["streamer"]
            if name not in names:
                if not streamer or clean_streamer(name) != streamer:
                    continue
                names.add(name)
            lifetime["points_gained"] += int(row["points_gained"] or 0)
            lifetime["points_spent"] += int(row["points_spent"] or 0)
            lifetime["watch_seconds"] += float(row["watch_seconds"] or 0.0)
            lifetime["streak_count"] += int(row["streak_count"] or 0)
        return sorted(names, key=str), lifetime

    @staticmethod
    def _current_of(entries, streamer, names):
        """The open watch session or live stream in ``entries`` (keyed by
        stored name) under any of ``names``, the cleaned name's first,
        reported under ``streamer``; None when there is none."""

        for name in [streamer] + [name for name in names if name != streamer]:
            if name in entries:
                return dict(entries[name], streamer=streamer)
        return None

    @staticmethod
    def _detail_summary(
        connection, streamer, names, lifetime, active, live, first_day, last_day
    ):
        """``streamer``'s window and all-time totals over every name in
        ``names``, shaped as a ``streamers()`` item."""

        matches = f"streamer IN ({', '.join('?' for _ in names)})"
        window = connection.execute(
            f"""
            SELECT COALESCE(SUM(points_gained), 0) AS points_gained,
                   COALESCE(SUM(points_spent), 0) AS points_spent,
                   COALESCE(SUM(watch_seconds), 0.0) AS watch_seconds,
                   COALESCE(SUM(watch_sessions), 0) AS watch_sessions,
                   COALESCE(SUM(stream_sessions), 0) AS stream_sessions,
                   COALESCE(SUM(streak_count), 0) AS streak_count,
                   MIN(first_seen) AS first_seen,
                   MAX(last_seen) AS last_seen
            FROM daily_stats WHERE {matches} AND day >= ? AND day <= ?
            """,
            (*names, first_day, last_day),
        ).fetchone()
        last_streak = connection.execute(
            f"""
            SELECT MAX(ts) FROM events
            WHERE type = 'watch_streak' AND {matches}
            """,
            names,
        ).fetchone()[0]
        item = {"streamer": streamer}
        item.update(dict(window))
        item.update(
            lifetime=lifetime,
            active_watch=active,
            live_stream=live,
            last_streak_at=last_streak,
            live_streak_at=None,
        )
        if live is not None:
            # One stream history and one set of claims across the names, so
            # a broadcast stored under another spelling still joins the
            # logical stream.
            history = [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT broadcast_id, started_at, ended_at, end_reason
                    FROM streams WHERE {matches}
                    ORDER BY started_at, id
                    """,
                    names,
                )
            ]
            claims = [
                (float(row["ts"]), _metadata_broadcast_id(row["metadata"]))
                for row in connection.execute(
                    f"""
                    SELECT ts, metadata FROM events
                    WHERE type IN ('watch_streak', 'watch_streak_confirmed')
                      AND {matches}
                    """,
                    names,
                )
            ]
            item["live_streak_at"] = _live_streak_at(live, history, claims)
        _observe_current(item)
        return item

    def streamer_detail(self, streamer, days=90, now=None):
        """One streamer's drill-down.  Rows an earlier build stored under
        another spelling of the name are read too (``_detail_names``), as
        ``all_streamers`` lists them under the cleaned name, and everything
        is reported under the cleaned name."""

        streamer = clean_streamer(streamer)
        now = float(now or time.time())
        cutoff_day = first_window_day(now, days)
        today = utc_day(now)
        cutoff = day_start(cutoff_day)
        end = _window_end(now)
        with self._read_connection() as connection:
            names, lifetime = self._detail_names(connection, streamer)
            matches = f"streamer IN ({', '.join('?' for _ in names)})"
            # Two spellings can each have a row for a day: one row per day.
            daily_rows = connection.execute(
                f"""
                SELECT day, ? AS streamer,
                       SUM(watch_seconds) AS watch_seconds,
                       SUM(watch_sessions) AS watch_sessions,
                       SUM(stream_sessions) AS stream_sessions,
                       SUM(points_gained) AS points_gained,
                       SUM(points_spent) AS points_spent,
                       SUM(streak_count) AS streak_count,
                       MIN(first_seen) AS first_seen,
                       MAX(last_seen) AS last_seen
                FROM daily_stats
                WHERE {matches} AND day >= ? AND day <= ?
                GROUP BY day ORDER BY day
                """,
                (streamer, *names, cutoff_day, today),
            ).fetchall()
            # The newest 100 of each within the same window as the totals
            # (the daily rows carry the full points series).
            watch_rows = connection.execute(
                f"""
                SELECT * FROM watch_sessions
                WHERE {matches} AND {_OVERLAPS_WINDOW}
                ORDER BY started_at DESC LIMIT 100
                """,
                (*names, end, cutoff, cutoff),
            ).fetchall()
            stream_rows = connection.execute(
                f"""
                SELECT * FROM streams WHERE {matches} AND {_OVERLAPS_WINDOW}
                ORDER BY started_at DESC LIMIT 100
                """,
                (*names, end, cutoff, cutoff),
            ).fetchall()
            event_rows = connection.execute(
                f"""
                SELECT * FROM events WHERE {matches} AND ts >= ? AND ts < ?
                  AND {_LISTED_EVENT_TYPES}
                ORDER BY ts DESC LIMIT 100
                """,
                (*names, cutoff, end),
            ).fetchall()
            # The Streak history list: the newest 20 awards in the window,
            # apart from the list above, which other events can fill.  Read
            # here, from the same snapshot and names as the rest of the
            # drill-down.
            streak_rows = connection.execute(
                f"""
                SELECT * FROM events WHERE {matches} AND ts >= ? AND ts < ?
                  AND type = 'watch_streak'
                ORDER BY ts DESC, id DESC LIMIT {_DETAIL_STREAK_LIMIT}
                """,
                (*names, cutoff, end),
            ).fetchall()
            point_rows = connection.execute(
                f"""
                SELECT * FROM points WHERE {matches} AND ts >= ? AND ts < ?
                ORDER BY ts DESC, id DESC LIMIT 100
                """,
                (*names, cutoff, end),
            ).fetchall()
            drop_rows = connection.execute(
                f"""
                SELECT * FROM drops WHERE {matches} AND ts >= ? AND ts < ?
                ORDER BY ts DESC, id DESC LIMIT 100
                """,
                (*names, cutoff, end),
            ).fetchall()
            games = self._game_rows(connection, cutoff_day, today, cutoff, end, names)
            # The summary comes from the same snapshot as the rows above.
            active = self._current_of(
                self._active_watches(connection, now), streamer, names
            )
            live = self._current_of(
                self._live_streams(connection, now), streamer, names
            )
            summary = self._detail_summary(
                connection, streamer, names, lifetime, active, live, cutoff_day, today
            )
        watch_sessions = []
        for row in watch_rows:
            item = dict(row, streamer=streamer)
            item["active"] = active is not None and active["id"] == item["id"]
            watch_sessions.append(item)
        streams = []
        for row in stream_rows:
            item = dict(row, streamer=streamer)
            # The importer's own record (see _SCHEMA_5).
            item.pop("offline_gaps", None)
            item["active"] = live is not None and live["id"] == item["id"]
            # Measured on the server's clock, as in sessions().
            finished = item["ended_at"]
            if finished is None:
                finished = now if item["active"] else item["last_seen_at"]
            item["duration_seconds"] = max(0.0, finished - item["started_at"])
            streams.append(item)
        return {
            "streamer": streamer,
            "days": int(days),
            "generated_at": now,
            "summary": summary,
            "daily": [dict(row) for row in daily_rows],
            "watch_sessions": watch_sessions,
            "streams": streams,
            "events": [dict(row, streamer=streamer) for row in event_rows],
            "streaks": [dict(row, streamer=streamer) for row in streak_rows],
            "points": [dict(row, streamer=streamer) for row in point_rows],
            "drops": [dict(_drop_item(row), streamer=streamer) for row in drop_rows],
            "games": games,
        }

    def daily(self, days=30, streamer=None, now=None):
        now = float(now or time.time())
        days = max(1, int(days))
        first_day = first_window_day(now, days)
        streamer = clean_streamer(streamer) if streamer else None
        with self._read_connection() as connection:
            names = self._filter_names(connection, streamer, (), first_day)
            if names is not None:
                # Two spellings can each have a row for a day: one row per
                # day, under the cleaned name, as in the drill-down.
                rows = connection.execute(
                    f"""
                    SELECT day, ? AS streamer,
                           SUM(watch_seconds) AS watch_seconds,
                           SUM(watch_sessions) AS watch_sessions,
                           SUM(stream_sessions) AS stream_sessions,
                           SUM(points_gained) AS points_gained,
                           SUM(points_spent) AS points_spent,
                           SUM(streak_count) AS streak_count,
                           MIN(first_seen) AS first_seen,
                           MAX(last_seen) AS last_seen
                    FROM daily_stats
                    WHERE day >= ? AND {_streamer_in(names)}
                    GROUP BY day ORDER BY day
                    """,
                    (streamer, first_day, *names),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT day,
                           COALESCE(SUM(points_gained), 0) AS points_gained,
                           COALESCE(SUM(points_spent), 0) AS points_spent,
                           COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                           COALESCE(SUM(watch_sessions), 0) AS watch_sessions,
                           COALESCE(SUM(stream_sessions), 0) AS stream_sessions,
                           COALESCE(SUM(streak_count), 0) AS streak_count,
                           MIN(first_seen) AS first_seen,
                           MAX(last_seen) AS last_seen
                    FROM daily_stats WHERE day >= ?
                    GROUP BY day ORDER BY day
                    """,
                    (first_day,),
                ).fetchall()
        by_day = {row["day"]: dict(row) for row in rows}
        result = []
        start = day_start(first_day)
        for offset in range(days):
            day = utc_day(start + (offset * SECONDS_PER_DAY))
            result.append(
                by_day.get(day)
                or {
                    "day": day,
                    "points_gained": 0,
                    "points_spent": 0,
                    "watch_seconds": 0.0,
                    "watch_sessions": 0,
                    "stream_sessions": 0,
                    "streak_count": 0,
                    "first_seen": None,
                    "last_seen": None,
                }
            )
        return result

    def sessions(
        self,
        kind="watch",
        days=30,
        streamer=None,
        limit=100,
        offset=0,
        now=None,
    ):
        now = float(now or time.time())
        cutoff = day_start(first_window_day(now, days))
        end = _window_end(now)
        streamer = clean_streamer(streamer) if streamer else None
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._read_connection() as connection:
            if kind == "stream":
                names = self._filter_names(connection, streamer, ("streams",))
                where, params = _OVERLAPS_WINDOW, (end, cutoff, cutoff)
                if names is not None:
                    where += f" AND {_streamer_in(names)}"
                    params += tuple(names)
                total = connection.execute(
                    f"SELECT COUNT(*) FROM streams WHERE {where}", params
                ).fetchone()[0]
                rows = connection.execute(
                    f"""
                    SELECT id, streamer, broadcast_id, started_at, ended_at,
                           last_seen_at, title, game
                    FROM streams WHERE {where}
                    ORDER BY started_at DESC LIMIT ? OFFSET ?
                    """,
                    params + (limit, offset),
                ).fetchall()
                live_ids = {
                    item["id"] for item in self._live_streams(connection, now).values()
                }
                items = []
                for row in rows:
                    item = dict(row)
                    item["streamer"] = _reported_name(item["streamer"], streamer)
                    item["active"] = item["id"] in live_ids
                    finished = item["ended_at"]
                    if finished is None:
                        finished = now if item["active"] else item["last_seen_at"]
                    item["duration_seconds"] = max(0.0, finished - item["started_at"])
                    items.append(item)
            elif kind == "run":
                total = connection.execute(
                    f"SELECT COUNT(*) FROM runs WHERE {_OVERLAPS_WINDOW}",
                    (end, cutoff, cutoff),
                ).fetchone()[0]
                rows = connection.execute(
                    f"""
                    SELECT * FROM runs WHERE {_OVERLAPS_WINDOW}
                    ORDER BY started_at DESC LIMIT ? OFFSET ?
                    """,
                    (end, cutoff, cutoff, limit, offset),
                ).fetchall()
                live_runs = self._live_runs(connection, now)
                items = []
                for row in rows:
                    item = dict(row)
                    item["active"] = (
                        item["ended_at"] is None and item["id"] in live_runs
                    )
                    finished = item["ended_at"]
                    if finished is None:
                        finished = now if item["active"] else item["last_seen_at"]
                    item["duration_seconds"] = max(0.0, finished - item["started_at"])
                    items.append(item)
            else:
                names = self._filter_names(connection, streamer, ("watch_sessions",))
                where, params = _OVERLAPS_WINDOW, (end, cutoff, cutoff)
                if names is not None:
                    where += f" AND {_streamer_in(names)}"
                    params += tuple(names)
                total = connection.execute(
                    f"SELECT COUNT(*) FROM watch_sessions WHERE {where}", params
                ).fetchone()[0]
                rows = connection.execute(
                    f"""
                    SELECT id, streamer, broadcast_id, reason, started_at,
                           ended_at, last_seen_at, watch_seconds
                    FROM watch_sessions WHERE {where}
                    ORDER BY started_at DESC LIMIT ? OFFSET ?
                    """,
                    params + (limit, offset),
                ).fetchall()
                active_ids = {
                    item["id"]
                    for item in self._active_watches(connection, now).values()
                }
                items = []
                for row in rows:
                    item = dict(row)
                    item["streamer"] = _reported_name(item["streamer"], streamer)
                    item["duration_seconds"] = max(
                        0.0, float(item["watch_seconds"] or 0.0)
                    )
                    item["active"] = item["id"] in active_ids
                    items.append(item)
        return {
            "kind": kind,
            "days": int(days),
            "limit": limit,
            "offset": offset,
            "total": int(total or 0),
            "sessions": items,
        }

    def events(
        self,
        event_type=None,
        days=30,
        streamer=None,
        limit=100,
        offset=0,
        now=None,
    ):
        now = float(now or time.time())
        cutoff = day_start(first_window_day(now, days))
        streamer = clean_streamer(streamer) if streamer else None
        event_type = str(event_type).strip().lower() if event_type else None
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = "ts >= ? AND ts < ? AND (? IS NULL OR type = ?)"
        params = (cutoff, _window_end(now), event_type, event_type)
        if event_type is None:
            where += f" AND {_LISTED_EVENT_TYPES}"
        with self._read_connection() as connection:
            names = self._filter_names(connection, streamer, ("events",))
            if names is not None:
                where += f" AND {_streamer_in(names)}"
                params += tuple(names)
            total = connection.execute(
                f"SELECT COUNT(*) FROM events WHERE {where}", params
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT * FROM events WHERE {where}
                ORDER BY ts DESC LIMIT ? OFFSET ?
                """,
                params + (limit, offset),
            ).fetchall()
        return {
            "days": int(days),
            "limit": limit,
            "offset": offset,
            "total": int(total or 0),
            "events": [
                dict(row, streamer=_reported_name(row["streamer"], streamer))
                for row in rows
            ],
        }

    def activity(self, days=30, streamer=None, now=None):
        """Return per-streamer, per-day watch and live time for a heatmap.

        One row per streamer under the name ``clean_streamer`` makes, each
        day summed over every spelling their rows are stored under, as in
        the Streamers list; without a filter, a stored name that cleans to
        "" is nobody's and has no row (``all_streamers``)."""

        now = float(now or time.time())
        days = max(1, int(days))
        first_day = first_window_day(now, days)
        cutoff = day_start(first_day)
        streamer = clean_streamer(streamer) if streamer else None
        day_list = [
            utc_day(cutoff + (offset * SECONDS_PER_DAY)) for offset in range(days)
        ]
        cells = {}

        def cell(streamer_name, day):
            key = (streamer_name, day)
            if key not in cells:
                cells[key] = {
                    "watch_seconds": 0.0,
                    "live_seconds": 0.0,
                    "points_gained": 0,
                    "streak_count": 0,
                }
            return cells[key]

        with self._read_connection() as connection:
            stored = self._filter_names(connection, streamer, ("streams",), first_day)
            if stored is None:
                matches, parameters = "", ()
            else:
                matches, parameters = f"AND {_streamer_in(stored)}", tuple(stored)

            def row_name(row):
                # Every spelling is one row under the cleaned name.
                return clean_streamer(row["streamer"]) if stored is None else streamer

            daily_rows = connection.execute(
                f"""
                SELECT day, streamer,
                       COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                       COALESCE(SUM(points_gained), 0) AS points_gained,
                       COALESCE(SUM(streak_count), 0) AS streak_count
                FROM daily_stats
                WHERE day >= ? AND day <= ? {matches}
                GROUP BY day, streamer
                """,
                (day_list[0], day_list[-1], *parameters),
            ).fetchall()
            for row in daily_rows:
                name = row_name(row)
                if stored is None and not name:
                    continue
                item = cell(name, row["day"])
                item["watch_seconds"] += float(row["watch_seconds"] or 0.0)
                item["points_gained"] += int(row["points_gained"] or 0)
                item["streak_count"] += int(row["streak_count"] or 0)
            stream_rows = connection.execute(
                f"""
                SELECT id, streamer, started_at, ended_at, last_seen_at
                FROM streams
                WHERE started_at <= ?
                  -- An open stream may still be live, however old its
                  -- newest record; its end is decided below.
                  AND (ended_at IS NULL OR ended_at >= ?)
                  {matches}
                """,
                (now, cutoff, *parameters),
            ).fetchall()
            live_ids = {
                item["id"] for item in self._live_streams(connection, now).values()
            }

        for row in stream_rows:
            name = row_name(row)
            if stored is None and not name:
                continue
            start = max(float(row["started_at"]), cutoff)
            finished = row["ended_at"]
            if finished is None:
                finished = now if row["id"] in live_ids else row["last_seen_at"]
            end = min(float(finished), now)
            while start < end:
                day = utc_day(start)
                chunk_end = min(end, day_start(day) + SECONDS_PER_DAY)
                if day in day_list:
                    cell(name, day)["live_seconds"] += max(0.0, chunk_end - start)
                start = chunk_end

        names = sorted({key[0] for key in cells})
        return {
            "days": days,
            "day_list": day_list,
            "streamers": [
                {
                    "streamer": name,
                    "days": {
                        day: cells[(name, day)]
                        for day in day_list
                        if (name, day) in cells
                    },
                }
                for name in names
            ],
        }

    # -- drops and games -------------------------------------------------------
    @staticmethod
    def _game_rows(connection, first_day, last_day, start, end, names=None):
        """Per-game totals: watch time and points from ``first_day`` to
        ``last_day``, and the claims from ``start`` until ``end``.  Drops
        without a game (most quests) are one row with ``game`` None.

        ``names`` (stored names) limits them to those streamers; without
        it, every streamer's rows count.  The channels per game are counted
        by the name ``clean_streamer`` makes, so one streamer's spellings
        count once, and a name that cleans to "" is no channel (as
        ``all_streamers`` doesn't list it)."""

        if names is None:
            matches = ""
            parameters = ()
        else:
            matches = f"AND streamer IN ({', '.join('?' for _ in names)})"
            parameters = tuple(names)
        games: dict[Any, dict[str, Any]] = {}
        # game -> the channels with watch time, points or drops for it.
        channels: dict[Any, set[Any]] = {}

        def game(name):
            if name not in games:
                games[name] = {
                    "game": name,
                    "watch_seconds": 0.0,
                    "points_gained": 0,
                    "drops": 0,
                    "quests": 0,
                    "streamers": 0,
                    "last_drop_at": None,
                }
            return games[name]

        for row in connection.execute(
            f"""
            SELECT game,
                   COALESCE(SUM(watch_seconds), 0) AS watch_seconds,
                   COALESCE(SUM(points_gained), 0) AS points_gained
            FROM daily_game_stats
            WHERE day >= ? AND day <= ? {matches}
            GROUP BY game
            """,
            (first_day, last_day, *parameters),
        ):
            item = game(row["game"])
            item["watch_seconds"] = float(row["watch_seconds"] or 0.0)
            item["points_gained"] = int(row["points_gained"] or 0)
        for row in connection.execute(
            f"""
            SELECT DISTINCT game, streamer FROM daily_game_stats
            WHERE day >= ? AND day <= ? {matches}
              AND (watch_seconds > 0 OR points_gained <> 0)
            UNION
            SELECT DISTINCT game, streamer FROM drops
            WHERE ts >= ? AND ts < ? {matches}
              AND streamer IS NOT NULL
            """,
            (first_day, last_day, *parameters, start, end, *parameters),
        ):
            name = clean_streamer(row["streamer"])
            if name:
                channels.setdefault(row["game"], set()).add(name)
        for row in connection.execute(
            f"""
            SELECT game, COUNT(*) AS drops, COALESCE(SUM(quest), 0) AS quests,
                   MAX(ts) AS last_drop_at
            FROM drops
            WHERE ts >= ? AND ts < ? {matches}
            GROUP BY game
            """,
            (start, end, *parameters),
        ):
            item = game(row["game"])
            item["drops"] = int(row["drops"] or 0)
            item["quests"] = int(row["quests"] or 0)
            item["last_drop_at"] = row["last_drop_at"]
        for name, counted in channels.items():
            if name in games:
                games[name]["streamers"] = len(counted)
        return sorted(
            (
                item
                for item in games.values()
                if item["watch_seconds"] > 0
                or item["points_gained"] != 0
                or item["drops"] > 0
            ),
            key=lambda item: (
                -item["watch_seconds"],
                -item["drops"],
                item["game"] is None,
                (item["game"] or "").lower(),
            ),
        )

    def games(self, days=30, streamer=None, now=None):
        """Watch time, points and drops per game in the window."""

        now = float(now or time.time())
        first_day = first_window_day(now, days)
        streamer = clean_streamer(streamer) if streamer else None
        with self._read_connection() as connection:
            games = self._game_rows(
                connection,
                first_day,
                utc_day(now),
                day_start(first_day),
                _window_end(now),
                # Every stored spelling; a name that cleans to "" matches
                # nothing, as before.
                self._filter_names(connection, streamer, ("daily_game_stats", "drops")),
            )
            since = self._games_since(connection)
        return {
            "days": int(days),
            "games": games,
            "games_since": since,
        }

    def drops(
        self,
        days=30,
        streamer=None,
        game=None,
        limit=100,
        offset=0,
        now=None,
    ):
        """Claimed drops in the window, newest first."""

        now = float(now or time.time())
        cutoff = day_start(first_window_day(now, days))
        streamer = clean_streamer(streamer) if streamer else None
        game = str(game).strip() if game else None
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where = "ts >= ? AND ts < ? AND (? IS NULL OR game = ?)"
        params = (cutoff, _window_end(now), game, game)
        with self._read_connection() as connection:
            names = self._filter_names(connection, streamer, ("drops",))
            if names is not None:
                where += f" AND {_streamer_in(names)}"
                params += tuple(names)
            total = connection.execute(
                f"SELECT COUNT(*) FROM drops WHERE {where}", params
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT * FROM drops WHERE {where}
                ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?
                """,
                params + (limit, offset),
            ).fetchall()
        return {
            "days": int(days),
            "limit": limit,
            "offset": offset,
            "total": int(total or 0),
            "drops": [
                dict(
                    _drop_item(row),
                    streamer=_reported_name(row["streamer"], streamer),
                )
                for row in rows
            ],
        }


def _drop_item(row):
    item = dict(row)
    try:
        benefits = json.loads(item.get("benefits") or "[]")
    except (TypeError, ValueError):
        benefits = []
    item["benefits"] = (
        [str(value) for value in benefits if isinstance(value, str) and value]
        if isinstance(benefits, list)
        else []
    )
    item["quest"] = bool(item.get("quest"))
    item.pop("dedupe_key", None)
    return item
