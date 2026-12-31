# History

[Back to the README](../README.md)

The optional **History** feature adds durable, account-scoped statistics to the
analytics server: watch sessions and watch time, live sessions, points gained
and spent, watch streaks, prediction events, claimed drops and quest rewards,
and watch time, points and drops per game. It serves them through a JSON API:
daily totals, an activity heatmap, streamer and game totals, the drops
claimed and a per-streamer drill-down, and the dashboard's **History** tab
shows them.

History runs only when `MINER_CONFIG["enable_analytics"]` is `True`, and is
served by the analytics server (`ANALYTICS_CONFIG`).

## How it records

While it mines, the miner writes down what it does, as it happens, in a
journal: one line per fact.

- **Watch time**: each minute-watched request Twitch accepted, with the time
  since the previous request for that channel. Time while requests failed or
  were skipped (for example, before the stream's spade URL loaded) is not
  counted.
- **Points**: each points message Twitch sent, with the amount earned.
- **Spends**: channel-point redemptions (with the reward's cost), the miner's
  own bets and the miner's own community-goal contributions.
- **Streams**: a channel going live or offline, and title or game changes.
- **Streaks**: each watch-streak award Twitch sent.
- **Events**: prediction results and placed predictions.
- **Drops**: each drop and quest reward Twitch accepted the claim of, with
  its rewards, campaign and game, and the channel Twitch credited it to. See
  [Drops and games](#drops-and-games).

History then adds the journal up in its own thread every few seconds. Each
journal line has a unique position, so History never counts a line twice: a
restart, a crash or a database error in the middle of an import cannot change
the totals.

History records the streamers the miner tracks for their own sake: configured
and followed streamers. Channels it tracks only to farm Drops (category,
wildcard-category and badge discovery) are not recorded. A channel you also
configure is recorded as usual. Removing a channel from the configuration, or
the miner keeping it only for Drops, ends its History from then on; what was
recorded stays.

History also imports, once, what the existing per-streamer analytics data
holds from before it started recording: see
[Importing existing analytics data](#importing-existing-analytics-data).

## Drops and games

The History tab's **Drops claimed** card and list show every drop and quest
reward the miner claimed, and the **Games** table shows watch time, points
gained and drops for each game in the selected window. Selecting a game lists
only its drops. A streamer's drill-down shows the games watched on that
channel and the drops credited to it.

- **Drops** are the account's, not a channel's: History records every claim
  Twitch accepted, also of drops earned on channels the miner tracks only to
  farm Drops. A claim is counted once, also when a later run sees it again.
  A drop claimed by hand in the browser is counted only if the miner also
  tried to claim it and Twitch answered that it already was. Twitch doesn't
  say when it was claimed, so it is dated when the miner was told, and can
  land in a later day's counts than the claim.
- **Game event drops**, which Twitch awards without a claim (they are listed
  in the inventory as awarded), are recorded when the miner marks the drop's
  row captured in the Drops data, dated when Twitch awarded them. That needs
  analytics on. An award counts once however often the inventory reports it; a
  new award of the same reward counts again. A row is marked in one of two
  ways:
  - **At startup**, the inventory's awards are matched to the rows of an
    existing Drops data file by the reward's name and image. The row is marked
    captured but the drop is not recorded when it could be several awards (the
    same reward awarded more than once, with nothing to tell them apart), when
    the award's time can't be read or is after the drop ended, or when another
    drop's row could be the same award, already captured ones included. A drop
    is recorded only in the pass that marks its row captured.
  - **While running**, a row is marked when Twitch's list of a channel's Drops
    says the drop is claimed, or when the inventory shows an award with the
    reward's ID, made within the drop's own dates and the last day, that
    could be no other drop the miner knows of and not made before the
    inventory last showed the drop still minutes short of it. The miner knows a drop's own
    dates only once the inventory has listed it in progress in the same run.
    The drop is recorded once an inventory read shows such an award, in the
    same run and within a day of the row being marked. If the miner stops
    first, the drop isn't recorded: the restored row is captured, which the
    startup scrape skips. A missed record is preferred over recording an
    award that may be another drop's.

  A drop whose row was marked captured before (by a version without this, or
  in a run whose journal couldn't start; the journal runs whenever analytics
  is on) isn't recorded later. The one-time import of the Drops data (see
  [Importing existing analytics data](#importing-existing-analytics-data))
  counts such a drop only if it runs after the row was marked captured;
  otherwise the drop is missing from History.
- **Channel:** a drop is credited to the channel Twitch last named for its
  progress (Twitch counts a drop's progress on one channel at a time, and can
  name a channel other than the one the miner asked about). The miner learns
  that while it watches, so a drop claimed before it saw any progress in this
  run, for example right after a restart, has no channel until Twitch or the
  Drops data names one. Progress on a channel the miner doesn't track, such
  as one watched in the browser, isn't credited to a tracked channel named
  earlier.
  Selecting a channel in the drops list opens its drill-down, also for a
  channel History has no other records of.
- **Quests** (reward campaigns) usually have no game. They're listed as
  quests and grouped as **Quests (no game)** in the Games table.
- **Games:** watch time and points go to the game the stream showed when the
  miner recorded them. A stream that changes game moves to the new game from
  the next minute-watched request. Watch time on a stream History hasn't seen
  live, and points earned while the channel was offline (by Twitch's time
  for the points, allowing two minutes for the clocks), also between going
  offline and coming back live on the same broadcast, have no game, so the
  game totals can add up to less than the overall totals. A claim first
  recorded without its game or channel gets them when Twitch reports it with
  them.
- **Older databases:** a database made by a build without game totals counts
  them from the upgrade, and points imported from the analytics data have no
  game. The tab says from when game totals start. Drops imported from the
  Drops data still show under their game.

## Importing existing analytics data

The analytics data the miner already keeps for the Points tab
(`analytics/<username>/<streamer>.json`) holds the channel-points balance after
each points message, plus watch streaks and predictions. When History starts
recording, it adds what that data holds from before the journal began, so an
account that has mined for months doesn't start with an empty History tab.

- **What is imported:** points gained (from the change between two balances),
  spends recorded as `Spent`, watch streaks, and placed and finished
  predictions. Watch time and live sessions are not in the analytics data, so
  the imported days have none. The History tab says which days were imported.
- **Only before History:** only entries from before the second of the first
  journal record History holds are imported. Everything after it comes from
  the journal, so nothing is counted twice.
- **Which streamers:** only the streamers History records, as the miner lists
  them once it has loaded its streamers. Channels it tracks only for Drops,
  and streamers no longer in the configuration, are not imported. A streamer
  added to the configuration later is imported then.
- **Once:** each streamer is imported once per database, in small steps in
  History's own thread, so a large analytics folder doesn't slow down startup
  or mining. A file that can't be read is tried again later. One that isn't
  valid JSON is skipped, with a warning.
- **Deletes:** a streamer whose History was deleted is never imported, also
  not after the database is rebuilt.
- **Rebuilds:** a rebuilt database imports the analytics data again, up to the
  first journal record it was rebuilt from. That fills in what the rebuild
  lost, as far as the analytics data reaches.
- **Retention:** imported rows follow the same retention window as recorded
  ones. Rows older than it are pruned as soon as the import finishes, and
  their daily totals are kept.

- **Drops:** the claimed drops in the Drops tab's data
  (`analytics/<username>/drops_by_category.json`) are imported once, with
  their category as the game. That file keeps one entry per drop and
  category, and moves its time on whenever the miner sees the drop again, so
  an imported drop's time can be later than its claim. A drop counts once:
  one the journal recorded a claim of isn't imported again, whichever of the
  two History reads first, and a drop listed under more than one category is
  imported once. The Drops data marks a drop as
  captured once its minutes are complete, so an imported drop whose claim
  never went through (for example, because the game account isn't linked)
  is counted too, as the Drops tab counts it. Imported quests aren't marked
  as quests. Entries without a category, drops not completed, and entries
  credited to a streamer whose History was deleted are not imported.

To turn the automatic import off, set
`ANALYTICS_CONFIG["history_import_analytics"]` to `False`, or clear **Import
existing analytics data automatically** in the Config tab's **History** box.

With it off, the same box shows **Import existing analytics data** while some
streamer's analytics data hasn't been imported. The button runs the import
once, with the same rules as above. The request is saved in the database, so
a restart finishes it. The import covers the streamers the miner has loaded
while it runs. One loaded only later (added to the configuration, or one that
failed to load at a start) shows the button again, and the next import
resumes where it stopped. Once every streamer History records, and the Drops
data, has been imported, the button is hidden and the box says so. A streamer added to the
configuration later shows the button again; it isn't imported until it is
clicked. With the automatic import on, the box shows the import's progress
instead of the button. Until History has recorded the miner's first entry, the
import can't start, and the box says it is waiting for that. If the import
keeps failing, the box says it is retrying, and the miner's log has the
error. While the miner is stopped (the Windows app can keep
the dashboard open), History takes no import request, and the box says so.

`GET /history/import` reports whether the import is done (`complete`), and
`POST /history/import` starts it. `GET /history/health` reports the same under
`analytics_import`.

## Storage

Everything lives in the account's analytics folder, beside the existing
analytics files:

- `analytics/<username>/history/` holds the journal: `r<run>-<segment>.jsonl`
  files, a run counter, `imported` (the last file History has imported) and
  `deleted` (where each [streamer delete](#deleting-a-streamer) took effect,
  so a rebuilt database does not bring deleted History back).
  Each start of the miner is a new run. A file is closed at 4 MB, and the miner
  deletes closed files once History has imported them. If History cannot
  import for a long time, the miner keeps at most 64 MB and then deletes the
  oldest files, which History reports as gaps.
- `analytics/<username>/history.sqlite3` holds what History has imported.

The database uses SQLite WAL mode, indexed range queries and small daily
rollups. Raw rows are kept for 730 days by default. Set
`ANALYTICS_CONFIG["history_retention_days"]`, or **Keep raw rows** in the
Config tab's **History** box, to change the window; `0` keeps raw rows
forever. A change takes effect after a restart. The box saves only the
settings you change; a value it can't read (a variable, for example) shows
as "Set in config.py" and is left alone. The box saves at most 36500 days; a
larger value set in `config.py` is shown in a note under the box and is kept
until you enter another. The
`TCPM_HISTORY_RETENTION_DAYS` environment variable overrides the configured
value, and the Config tab says so when it is set. Daily rollups, including
the per-game totals, and the claimed drops are kept forever, so lifetime
totals remain available after raw rows are pruned. That holds while the
database does: a rebuilt database gets back the claims listed in the Drops
data, but the per-game totals, and claims recorded only in the journal, come
back only from the journal files still on disk.

Deleting the database while the miner is stopped makes History rebuild it
from the journal files still on disk at the next start. Those are usually only
the most recent ones, so a rebuild doesn't bring back older watch time or live
sessions. Older points, spends, watch streaks and predictions come back from
the analytics data, if it still holds them: see
[Importing existing analytics data](#importing-existing-analytics-data).

### Docker

Docker users should keep the existing `analytics` volume. With the documented
Compose setup, `./analytics` is mounted at `/usr/src/app/analytics`, so the
journal and database live in `/usr/src/app/analytics/<username>/`. They are
deleted with the volume; use a persistent bind mount or named volume if you
want to keep History across container replacement.

### Network shares

SQLite locking and WAL are unreliable on network shares such as NFS and SMB.
Keep the analytics directory on local disk. If the database is on a network
share, expect lock errors, slow queries or a database rebuild. History logs a
warning and retries or rebuilds; mining and the existing points chart
continue. A failure that keeps repeating logs its traceback at most once a
minute.

## Concurrency

- The miner's threads append to the journal under one lock. Writing never
  stops mining: a failed write is logged (at most once a minute) and that line
  is lost.
- History is the only normal writer of the database. Deleting a streamer from
  the dashboard is the only writer that runs on a request thread; both are
  serialized by a process-local lock.
- Every database operation opens a short-lived connection. No SQLite
  connection is shared between threads, and readers open the database
  read-only. WAL mode lets them query while History writes.
- `busy_timeout` is set to five seconds so an external process holding a lock
  gets a chance to finish.

## Recovery

The schema version is stored in `PRAGMA user_version`. If the file was written
by an older schema than the running build uses (including databases from
development builds of this feature), or SQLite reports that it is corrupt, the
file and its `-wal`/`-shm` companions are moved to a
`history.sqlite3.bak-<timestamp>` backup and a fresh database is created from
the journal files on disk. Locked or unwritable databases are left alone;
History logs a warning and retries without affecting the miner. So is a
database whose schema version can't be read: History doesn't know which
version wrote it, so it is not moved aside. If the warning says the file is
damaged, move `history.sqlite3` and its `-wal`/`-shm` files aside yourself and
History starts a new database.

A database from the build before drops and game totals (schema 4) is upgraded
in place instead: the journal files it was imported from are gone, so a
rebuild would lose its History. Going back to that build afterwards rebuilds
the database as described above.

`GET /history/health` reports the import position and counts problems:

- `gaps`: journal lines lost, for example the last lines of a crash or files
  the size limit deleted before History imported them.
- `damaged_lines`: lines that could not be read, such as a line cut off by a
  crash.
- `skipped_segments`: journal files that could not be read for over an hour
  and were skipped.
- `missing_segments`: files deleted before History finished them, including
  whole miner runs the size limit deleted while History was not running. It is
  a lower bound: History counts one file for each missing run. A run whose
  journal could not be opened at all also counts as one.

A database written by a newer version of the miner (a higher schema version),
for example after going back to an older Docker tag, is never moved aside or
changed. History stays off in the older version: it logs one warning and the
History tab says why, while mining carries on. History reads the version again
before every write to the database, before a delete, before it moves a database
aside, and at least once a minute while it has nothing to write. So this also
holds when a newer version upgrades the database while an older one is still
running on it (two miners sharing one folder isn't supported, so this is best
effort: there is no lock between them). The journal keeps what History couldn't
import, up to its size limit, so the newer version imports it when you go back
to it. Releases up to 3.24.0 rebuild such a database instead, which loses older
History.

On Python 3.11, one more case can touch a newer version's files. If a newer
version upgrades the database just as an older one starts History or writes to
it (after the older one's check, before it locks the database to write), the
older one reads the version again once it holds the lock and still turns
History off, writing nothing. But closing its connection may copy the newer
version's `-wal` file into `history.sqlite3`.
That changes no data. Python 3.12 and later leave the `-wal` alone.

## Deleting a streamer

The History tab's **Streamers** table lists the streamers active in the
selected window. A streamer last seen before the longest window (one year), or
one with only events (such as predictions) and no watch time or points, isn't
in it. Select **show every streamer with History** above the table to list
every streamer History holds anything for, with when it last saw them,
whatever the window; **show this window only** goes back. The **Streamer**
filter applies to both lists: with a streamer selected, either shows only that
streamer. The list of every streamer reads all of History, so it is read again
when you press **Refresh**, switch to it or change the selection, and otherwise
at most every 5 minutes; the tab's other panels still refresh every minute. If
it can't be read, the **Streamers** box says so (the other panels still show
their data) and still offers **show this window only**. Selecting a streamer
in either list, in the drops list or in **Recent events** opens their
drill-down. A drill-down for a streamer with nothing in the window shows empty
window totals, but still their all-time totals. Names are matched without
case or surrounding spaces, so rows an older version stored as, say, `Alice`
are listed, shown in the drill-down and deleted together with `alice`'s. Every
list and panel reports those rows under `alice`: the windowed **Streamers**
table has one row for `alice` with the totals of every spelling (the same
totals as the drill-down it opens), the activity heatmap one row, and the
Streamer filter of the other panels (daily chart, sessions, events, activity,
games and drops) includes them. The overview's streamer counts and each game's
channel count count `alice` once. A name of spaces only belongs to nobody and
isn't listed or counted as a streamer, though its points and watch time still
count in the overview's totals.

There are two ways to delete a streamer's History from the dashboard:

- **Delete history** in a streamer's drill-down on the History tab deletes only
  their History: points, spends, predictions, watch and live sessions, watch
  streaks, the drops credited to their channel, their game totals, and their
  daily and all-time totals. A deleted drop stays deleted when Twitch reports
  its claim again later, and when the Drops data import runs again after the
  database is rebuilt: History saves the deleted claims beside the journal
  with the delete. A drop claimed before the delete but only credited to the
  channel since (its channel wasn't known yet) is deleted too. Their
  analytics data and the Points tab are not changed.
- Deleting a streamer's analytics data on the Points tab also clears that
  streamer's History.

Neither removes the streamer from your miner configuration. For a streamer
still in it, what the miner does after the delete is recorded again, so the
streamer comes back to History with their new activity. For a streamer you
have already removed from the configuration, the delete is the final cleanup.

In both cases, everything the miner journalled for that streamer before
the delete stays deleted, including lines History had not imported yet;
anything after it is recorded as usual, also after the database is rebuilt
from the journal. If History cannot be cleared, for
example while it is still starting or because another process holds a lock on
the database, the delete returns an error and changes nothing, so you can retry
it; a delete from the Points tab then keeps the analytics data too. The delete
takes effect when History saves it beside the journal; if the database fails
only after that (for example because the disk is full), the delete still
returns an error, and History finishes clearing the database before it imports
anything else. If the save itself fails but the disk kept part of it, History
may finish the delete after a restart; it then removes only what was recorded
before the delete, never anything imported since.

A delete waits for History to finish what it is importing. If History has
not answered after 30 seconds, the History tab says the delete may still
finish, shows what is there now and lets you delete again; it still updates
when the delete finishes.

## Watch streaks

The streamer list shows the last streak award and, for a live streamer,
whether the current stream's streak was awarded. A broadcast that starts less
than 26 minutes after the previous one ended is treated as the same stream,
the same rule the miner uses before it farms a streak (see
[Logical streams](watch-streak.md#logical-streams)). A broadcast ends when the miner last saw it
live, not when it noticed the stream was offline, which after a network outage
or a suspended machine can be much later. When the miner doesn't know when it
last saw a broadcast live, the next broadcast is never treated as the same
stream. Streams recorded by older versions end when the miner noticed. A streak Twitch confirmed through
its milestone without a points message, or credited to an earlier broadcast,
still counts as claimed for the current stream. After a restart, a claim the
watch-streak cache already knows is recorded again, so a badge missed by an
earlier process still appears while the stream is live.

## Limitations

- Watch time is what the miner credited for accepted minute-watched requests,
  not what Twitch counted.
- Watch seconds count on the UTC day of the computer's clock when they were
  credited; after a clock change some may land on a neighbouring day. Points
  and spends count on the day of Twitch's timestamp.
- A streak award is matched to the stream it was earned on by comparing
  Twitch's time with the computer's, as the miner does when it credits a
  streak. After the computer's clock was off by more than two minutes, an
  award may not be matched to a stream: it is still counted, but the
  streamer list does not show it as the live stream's streak.
- A reward or streak award whose points message Twitch never sent is not
  counted. In eight days of one miner's logs this happened to 7 of about 4,770
  rewards.
- Spends are counted only for redemptions, the miner's own bets and the
  miner's own community-goal contributions. A bet or a goal contribution made
  by hand in the browser is not counted. Stopping the miner cancels bets
  still waiting to be placed and starts no new bet or contribution; one
  still being made 30 seconds after the miner began stopping is not counted
  (the miner logs a warning).
- A miner crash can lose the last journal lines not yet written to disk.
- If History cannot import while the journal grows past 64 MB, the oldest
  unimported lines are deleted (reported as gaps). A journal file unreadable
  for over an hour is skipped (reported).
- A points message Twitch repeated two or more runs later would be counted
  again, and one without a timestamp is not checked for repeats. Neither was
  seen in eight days of logs.
- For a run that crashed, the "active" and "live" badges stop once its newest
  journal line is three minutes old.
- Drops Twitch awards without a claim, such as game event drops, are not
  recorded as they happen. Those the Drops data marked as captured before
  History started are imported with it.
- Imported points are worked out from the balances in the analytics data. A
  change made while the miner was not recording it, such as points earned or
  spent in the browser between two entries, is counted with the next entry
  when it fits that entry (a gain on an earning entry, a loss on a `Spent`
  one). Otherwise only the balance is kept. A bet on a prediction is counted
  only if the analytics data recorded it as `Spent`.
- The analytics data keeps whole seconds, so entries in the same second as
  History's first journal record can't be told apart from what the journal
  recorded, and aren't imported. That's at most one second of points per
  streamer.

## API

The endpoints use the analytics server's existing authentication. All of them
are read-only except `DELETE /history/streamer/<name>` and
`POST /history/import`. They return `503` until History has opened its
database; the two `/history/import` endpoints also return `503` once History
has stopped (the Windows app can keep the dashboard open after the miner
stops). `days=N` covers today and the `N - 1` UTC days
before it, so `days=1` is today only. `streamer=<name>` is matched without case
or surrounding spaces, so it includes rows an older version stored under a
differently spelled name. With or without it, rows are reported under the
cleaned name (lower case, without surrounding spaces), and the per-streamer
lists (`/history/streamers`, `/history/activity`) have one item per cleaned
name.

| Endpoint | Purpose |
| --- | --- |
| `GET /history/overview?days=30` | Window and lifetime totals, including `drops`; `imported_before` is when the imported analytics data ends, if any was imported; `games_since` is when the game totals start, for a database that gained them later or imported analytics data |
| `GET /history/streamers?days=30` | Streamer list and live streak state: one item per streamer, with the same totals as the drill-down's `summary` |
| `GET /history/streamers/all` | Every streamer with any History row, whatever its age, newest first: `streamer` (lower case, without surrounding spaces, as History stores names) and `last_seen` (the newest time History recorded for them, or `null` when none of their rows has a time it can read). These are the streamers [Delete history](#deleting-a-streamer) has something to delete for, including rows an older version stored under a differently spelled name |
| `GET /history/streamer/<name>?days=90` | Per-streamer drill-down: daily totals and games for the window, and the newest 100 watch sessions, streams, events, points messages and drops credited to the channel in it. Its events are the ones Recent events lists, without the internal `watch_streak_confirmed` rows; `streaks` is the newest 20 `watch_streak` events in the window, which the drill-down's Streak history shows. Both include rows an older version stored under a differently spelled name, reported under the cleaned name |
| `GET /history/daily?days=30&streamer=<name>` | Daily chart series |
| `GET /history/sessions?kind=watch\|stream\|run` | Recent sessions |
| `GET /history/events?type=<type>` | Recent events |
| `GET /history/activity?days=30` | Activity heatmap data |
| `GET /history/games?days=30&streamer=<name>` | Watch time, points and drops per game; drops without a game (most quests) are one row with `game` `null` |
| `GET /history/drops?days=30&game=<game>&streamer=<name>` | Claimed drops, newest first (`limit`, `offset`) |
| `GET /history/health` | Database readiness, the journal import status and the analytics data import's progress (`analytics_import`); `recording` is `false` while History is not running |
| `GET /history/import` | Whether the analytics data has been imported: `complete` once every streamer History records is done; also `automatic`, `requested`, `waiting_for_journal` (no journal record to start from yet), `failing` (History's last attempt failed), `streamers_waiting`, `streamers_done`, `imported` and `boundary` |
| `POST /history/import` | Start the analytics data import, as described in [Importing existing analytics data](#importing-existing-analytics-data); returns the same status |
| `DELETE /history/streamer/<name>` | Delete one streamer's History, as described in [Deleting a streamer](#deleting-a-streamer) |
