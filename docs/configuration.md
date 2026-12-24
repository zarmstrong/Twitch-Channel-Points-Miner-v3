# Configuration

[Back to the README](../README.md)

## Configuration sections

| Name | Passed to | Purpose |
|---|---|---|
| `MINER_CONFIG` | `TwitchChannelPointsMiner(...)` | Account, priority, default streamer behavior, logging, notifications, and global runtime options. |
| `STREAMERS` | First argument of `mine(...)` | Ordered streamer logins or `Streamer` objects with per-channel overrides. Use `[]` when relying only on followers or categories. |
| `MINE_CONFIG` | Keyword arguments of `mine(...)` | Which stream sources run, followers, blacklist, category discovery, Drops diagnostics, and other mining-session options. Do not include `streamers` here. |
| `ANALYTICS_CONFIG` | `analytics(...)` | Analytics server options. Set to `None` to leave the server disabled. |

### MINER_CONFIG

`MINER_CONFIG` contains account-wide and constructor settings. At minimum, set
`username`. This is also where you configure mining priority, analytics storage,
SSL behavior, logging and notification integrations,
the number of concurrent streams watched, and the default `StreamerSettings`
inherited by channels without overrides. `streams_watched` accepts `1` or `2`
and defaults to `2`. This option allows Twitch Turbo users to limit the miner to
one concurrent viewing session: reports in issue #787 indicate that continuously
mining two channels alongside normal Twitch viewing may contribute to Turbo users
being served ads. Invalid values are logged and replaced with `2`.

#### Stream sources

The miner finds channels to watch from five sources. Each one is turned on or
off with its own setting in `MINE_CONFIG`, and `streamer_source_priority` in
`MINER_CONFIG` sets only their order.

| Source | `StreamerSource` | On/off setting in `MINE_CONFIG` | When the setting is missing |
|---|---|---|---|
| Explicit streamers | `STREAMERS` | `streamers_enabled` | On |
| Followed channels | `FOLLOWERS` | `followers` | Off |
| Categories | `CATEGORIES` | `categories_enabled` | On |
| Badge campaigns | `BADGES` | `auto_mine_badge_drops` | Off |
| Wildcard categories | `WILDCARD_CATEGORIES` | `wildcard_categories` | Off |

A source runs only when its setting is `True` itself. Turning off
`streamers_enabled` or `categories_enabled` keeps `STREAMERS` or
`MINE_CONFIG["categories"]` in `config.py` but stops mining them, so you can
turn them back on later without retyping the list. An empty list still finds
nothing, whatever the setting says. Badge campaigns also need
`drop_badge_catalog`, and wildcard categories need `category_drops_enabled`;
both are on by default.

`streamer_source_priority` sets which source gets the available viewing slots
first. Its default is configured streamers, followed channels, ordinary
category discovery, automatic badge campaigns, then the wildcard category
fallback:

```python
streamer_source_priority=[
    StreamerSource.STREAMERS,
    StreamerSource.FOLLOWERS,
    StreamerSource.CATEGORIES,
    StreamerSource.BADGES,
    StreamerSource.WILDCARD_CATEGORIES,
]
```

Move `StreamerSource.BADGES` to the front to prioritize earning badge Drops.
An empty list (`[]`) or `None` means this default order. The list never turns
a source on or off: the miner adds any source the list leaves out to the end,
in the default order above.

`MINE_CONFIG["followers_watch_streak"]` decides whether followed channels that
aren't in `STREAMERS` get watch streaks. Before this setting existed, a
non-empty `streamer_source_priority` that left out `StreamerSource.FOLLOWERS`
turned those streaks off. The miner keeps that rule while
`followers_watch_streak` is missing or `None`, and the configuration upgrade
writes the setting with the value the list gave: `False` for such a list
while `followers` is `True`, and `True` for an empty list or one that names
`StreamerSource.FOLLOWERS`. For such a list while `followers` is off, the
upgrade leaves the setting out and the list as it is, so the older rule keeps
applying: setting `followers` to `True` in `config.py` later keeps followed
channels' watch streaks off, as before, and turning Followers on in the
dashboard writes `"followers_watch_streak": True` (see below), as adding it to
the list used to. The upgrade also leaves the setting out when it can't tell
which list the miner gets or whether `followers` is on, for example when
`config.py` changes `MINER_CONFIG` or `MINE_CONFIG` after building it. When a
`web-config.json` from an older dashboard still has stream sources to move
into `config.py`, that move writes the setting the same way from the list and
the `followers` value it leaves, unless `config.py` already sets it. Followed
channels are mined either way while `followers` is `True`.

The `priority` rules are applied globally; source priority breaks ties within
each rule. For example, `Priority.DROPS` can reserve a slot for an active
category campaign before `Priority.ORDER` fills remaining slots with configured
streamers.

`StreamerSource.WILDCARD_CATEGORIES` is only ever populated once the
preferred `categories` pass leaves capacity idle for the cycle (see
[Wildcard category fallback](categories-and-drops.md#wildcard-category-fallback)) -- reordering it
only changes how it competes for a watch slot against `CATEGORIES`/`BADGES`
*when it has something to offer*, it does not make it activate any earlier.
It defaults to last so it never silently outranks a curated `categories` list
or `auto_mine_badge_drops`; move it earlier only if you deliberately want
wildcard-discovered streams to win watch slots over those sources when both
are eligible at once.

The web config dashboard's "Stream sources" list shows the same two things
separately. Each row's switch writes that source's own `MINE_CONFIG` setting,
and dragging the rows writes their order to `streamer_source_priority`. A save
writes only what changed: it leaves `streamer_source_priority` exactly as
written, `[]` included, when the order wasn't changed, and adds a source's
setting only when its switch was flipped. When a new order is saved for a
list that left out `StreamerSource.FOLLOWERS` while Followers is on and
`followers_watch_streak` is missing, the save also writes
`"followers_watch_streak": False`, so followed channels keep their watch
streaks off. While Followers is off, a new order for such a list keeps
`StreamerSource.FOLLOWERS` out of it and writes no setting, so the older rule
keeps applying: Followers keeps its place in the order when the miner can run
it there, and otherwise moves after the other sources until it is turned on.
When a save turns Followers on and `followers_watch_streak` is
missing, it also writes `"followers_watch_streak": True`, so followed channels
get their watch streaks, as they did when the switch added Followers to the
list (a running miner applies the setting on reload, while a new order waits
for a restart). When `streamer_source_priority` isn't a
plain list of `StreamerSource` values, or a source's `MINE_CONFIG` setting
isn't a plain `True` or `False`, or `config.py` uses or replaces
`MINER_CONFIG` or `MINE_CONFIG` after building it (even only to read it, such
as `print(MINE_CONFIG)`), the switches and the Save button are disabled: edit
them in `config.py`. With `drop_badge_catalog` off, the Badge campaigns switch
stays off and can't be turned on, and so does the Wildcard categories switch
with `category_drops_enabled` off.

Below the list, the Wildcard quests checkbox writes
`MINE_CONFIG["wildcard_quests"]` (only when it changes): with Wildcard
categories off, it looks for channels in the categories of quests outside
your category list once `categories` leaves capacity idle, with the wildcard
tier and limits. It is off by default, needs `category_drops_enabled`, and
changes nothing while Wildcard categories is on. The checkbox is shown
read-only, and a save leaves the setting as it is, when the switches are, or
when `config.py` sets it in a way the dashboard can't read: to something
other than a plain `True` or `False`, or where a computed key or a `**`
mapping in `MINE_CONFIG` could set it (one that comes after the last
`"wildcard_quests"` entry, or any when there is none, as in files from
before the setting). Add `"wildcard_quests": False,` at the end of
`MINE_CONFIG` to edit it from the dashboard. See
[Quests outside your categories](categories-and-drops.md#quests-outside-your-categories).

See [Settings](settings.md#settings) for the available priority, logger, streamer, and bet
objects. Keep credentials and integration tokens only in your private
`config/config.py`.

### STREAMERS

`STREAMERS` is the ordered list of fixed channels. Each entry can be a lowercase
login string or a `Streamer(...)` object when that channel needs custom
`StreamerSettings`. Use an empty list when mining exclusively from followed
channels or category discovery.

List order is a real priority control, not just a display preference:
`Priority.ORDER`'s tie-break and the final watch-slot selection both key off
each streamer's position in this list, so an earlier entry wins a contested
watch slot over a later one when nothing else distinguishes them. The web
config dashboard's "Configured streamers" list can be reordered by dragging
rows (via the handle icon); that writes straight back to this list's order in
`config.py`.

Streamer settings follow this precedence: settings on an individual `Streamer`,
then the default `streamer_settings` in `MINER_CONFIG`, then project defaults.
Plain strings in `STREAMERS` use the configured defaults.

Common streamer-list patterns:

```python
# Fixed list
STREAMERS = ["streamer1", "streamer2"]
MINE_CONFIG = {"followers": False, "categories": []}

# All followed channels
STREAMERS = []
MINE_CONFIG = {"followers": True, "followers_order": FollowersOrder.ASC}

# Fixed list plus followers, excluding selected users
STREAMERS = ["streamer1"]
MINE_CONFIG = {
    "followers": True,
    "followers_order": FollowersOrder.DESC,
    "blacklist": ["user1", "user2"],
}
```

### MINE_CONFIG

`MINE_CONFIG` contains the keyword arguments for the mining session. Use it to
combine followed channels with `STREAMERS`, apply a blacklist, configure follower
ordering, discover channels by category, and control category/Drop diagnostics.
The streamer list itself belongs in `STREAMERS`, not in this dictionary.

## ANALYTICS_CONFIG

Set `ANALYTICS_CONFIG` to `None` when the web server is not needed. Otherwise,
provide the keyword arguments for `analytics(...)`, such as `host`, `port`,
`refresh`, `days_ago`, `password`, `log_poll_interval`,
`history_retention_days`, and `history_import_analytics`. Analytics storage
also requires `MINER_CONFIG["enable_analytics"] = True`. See
[Analytics](analytics.md#analytics) for configuration and security guidance,
and [History](history.md#history) for the retention window, the import of
existing analytics data and the database location.

## Runner behavior

Docker, Windows, and source checkouts all use the stable application runner. It
loads `config/config.py`, starts analytics when configured, applies supported
configuration migrations, watches for supported live changes, and starts
mining. Directly constructing `TwitchChannelPointsMiner` and calling `.mine(...)`
is the legacy `run.py` workflow. The runner no longer runs a `run.py` itself: it
converts one to `config/config.py`, and stops with an explanation when it can't.
Existing installations can [migrate from run.py](migration.md#migrating-from-runpy).

The runner checks `config/config.py` every five seconds. Set
`TCPM_CONFIG_RELOAD_SECONDS` to change the interval in seconds. Values below one
second are raised to one, and an unset or blank value uses the default. Anything
that isn't a number of seconds up to one day (86400), such as `5s`, `nan` or
`inf`, stops startup with an error naming the variable.

At startup, the runner checks `CONFIG_VERSION`. Unversioned configurations are
backed up as `config.py.v0.bak` and upgraded in place. The migration adds missing
global `StreamerSettings` fields with their defaults and appends newly introduced
priority values to the existing priority list without reordering it. A config
created by a newer unsupported release is rejected rather than rewritten. The
obsolete Twitch `MINER_CONFIG["password"]` field is removed from both the active
configuration and any migration backup; Twitch authentication uses the TV
activation flow instead.
Generated Python is parsed before replacement. If an earlier migration left an
invalid file and a versioned backup exists, startup rebuilds the config from that
backup without overwriting it.

Migrations before 3.25.0 could add an import, such as `import logging`, below
the line that uses it, so loading the config stopped with "logging is used but
not defined". When loading stops like that for a name the migration imports,
and the config imports that name further down, the runner adds the import at
the top of the file, keeps the original as `config.py.late-imports.bak`, logs a
warning and loads the config again. Each retry runs the config's top-level code
once more. A config that loads is never changed this way. If the migration had
just removed the obsolete `password` and kept the result as
`config.py.v<N>.bak`, that backup gets the added import too, so the next schema
upgrade and the recovery of a config that no longer parses can still use it.
When that update fails, the backup keeps the text from before the repair, which
recovery can still use, and the warning says so. The next schema upgrade then
replaces that backup, because `config.py.late-imports.bak` holds the same text.
Keep `config.py.late-imports.bak` until then: without it the upgrade refuses to
replace a backup that differs from `config.py`.

If the repaired file can't be saved, for example on a read-only mount, this
start uses the repaired copy and the warning says which import to move
yourself. That's also the case when `config.py` is bind-mounted into Docker on
its own, rather than with its folder: the file can't be replaced there, and the
repair isn't written into it in place. A read-only config that the migration
also has to change, such as for a schema upgrade or to drop a UTF-8 byte order
mark, still stops, because that change is saved first.

### Configuration reload limitations

- New entries in `STREAMERS` are applied without a restart. Removing an
  explicitly configured streamer also removes its loaded state, chat connection,
  and channel PubSub subscriptions. A channel discovered from another enabled
  source, including a followed channel loaded at startup, remains loaded under
  that source. Its watch streak follows that source, as at startup; its
  other `STREAMERS` settings stay until a restart. A loaded channel that
  is listed in `STREAMERS` again gets the watch streak its entry gives it.
  New entries are loaded one at a time, so if one fails (Twitch doesn't
  answer, for example), the ones before it may already be loaded. The error
  is logged and the watcher applies the same file again on its next poll,
  loading the entries still missing once each. A save that takes the new
  entries out again, even one that restores the file's earlier bytes, removes
  the ones already loaded, and a channel another source loaded stays under
  that source. The rest of the save is applied meanwhile, so entries it
  takes out are removed even while another entry keeps failing to load. If
  another source (Followers, for example) loads a failing entry before it
  loads, the channel keeps that source's settings, apart from the watch
  streak `STREAMERS` gives it, until a restart.
  A removal goes through even if part of it fails (a channel's PubSub
  topics or chat, for example): the error is logged, the other removals
  still run, and a removed channel listed in `STREAMERS` again is loaded
  anew.
- Changes to `MINE_CONFIG["categories"]` trigger discovery after the watcher
  detects the edit. A category channel that discovery no longer finds is
  removed, unless another source still loads it or the lookup of its category
  failed (a lookup that keeps failing over several scheduled refreshes no
  longer keeps it). It is removed even if part of that fails. When its PubSub
  topics can't be removed, for example, the error is logged and the watcher
  applies the same file again on its next poll. A scheduled category refresh
  removes channels the same way, but after such an error the next one runs at
  its usual time. Its chat is left once the refresh is done: a failure there
  is only logged, and that chat is stopped again when the miner shuts down.
- `streamers_enabled`, `categories_enabled`, `wildcard_categories` and
  `wildcard_quests` are applied without a restart. Turning
  `streamers_enabled` off works like
  removing every entry from `STREAMERS`, and turning it on like adding them
  back. After a channel leaves `STREAMERS` this way, the miner looks for it in
  the mined categories straight away, so a channel that is live in one of
  them stays loaded from there. Turning `categories_enabled` off works like
  emptying `MINE_CONFIG["categories"]`. Turning `wildcard_categories` off
  while `wildcard_quests` stays on retires the wildcard channels found for
  other campaigns at once. When `categories` leaves capacity idle, the
  quest-only pass keeps or finds the channels of quest categories; otherwise
  every wildcard channel goes, as turning both off does, until it does.
- `followers`, `followers_watch_streak` and `auto_mine_badge_drops` are also
  applied without a restart. Turning `followers` on loads your followed
  channels as startup does (if Twitch doesn't return the follow list,
  Followers stays off and the next config change tries again), and turning
  it off removes the channels that only Followers loaded; a channel another source still loads stays under
  that source, and the miner looks for the removed ones in the mined
  categories straight away. `followers_watch_streak` changes the watch
  streak of the loaded followed channels that aren't in `STREAMERS`.
  If applying `followers` or `followers_watch_streak` stops partway (an
  error is logged, or the follow list doesn't load), a save that sets them
  back to their earlier values is still applied, undoing what the failed
  attempt changed. When a followed channel can't be added while `followers`
  is on (its PubSub subscription fails, for example), or the Drops campaign
  sync it needs doesn't start, the error is logged and the next config
  change reads the follow list again and loads what is missing, as when
  Twitch doesn't return the follow list. A followed channel whose channel
  id doesn't load from Twitch is logged and skipped, as at startup, and
  loaded only when the follow list is next read: Followers turned on again,
  a channel taken off the `blacklist`, a reload after such an error, or a
  restart. Turning it off removes the followed channels even if part of
  that fails (their PubSub topics or chat, for example), as the `blacklist`
  does.
  Turning `auto_mine_badge_drops` on runs a badge Drop check straight away,
  and turning it off removes the channels that only a badge campaign loaded.
  While it is on, a reload that makes another source drop channels also
  runs a badge Drop check straight away, so a channel that is live for an
  unearned badge stays loaded from there.
  A channel loaded by one source and picked up by another this way takes
  that source's watch streak rule but keeps its other settings until a
  restart.
- `blacklist` is applied without a restart. A channel added to it is removed
  at once, whatever loaded it (`STREAMERS`, Followers, a category or a badge
  campaign), including one being watched, and discovery skips it from then
  on. It is removed even if part of that fails (its PubSub topics or chat,
  for example): the error is logged and the watcher applies the same file
  again on its next poll. A channel taken off it is loaded again by the sources that would load
  it at startup: its `STREAMERS` entry, the follow list (read again from
  Twitch while `followers` is on; if Twitch doesn't return it, the next
  config change tries again), the mined categories and the badge Drop
  check. Names are compared in lowercase.
- `followers_order` and the order in `streamer_source_priority` apply after
  a restart.
- Changes to existing streamer settings, `MINER_CONFIG`, `ANALYTICS_CONFIG`, and
  non-category `MINE_CONFIG` options require a restart.
- Invalid configuration is logged and ignored. The watcher doesn't wait for
  another save: it loads the same file again on its next poll and logs the
  error each time, until a reload goes through. A `config.py` that calls
  `exit()` or `sys.exit()` while it is reloaded is treated the same way; the
  miner keeps running.

## Supervisor (optional)

The [supervisor directory](../supervisor/) provides an optional supervisor for
source checkouts on Windows, Linux, and macOS. It runs
`python -m TwitchChannelPointsMiner.runner --config-dir config`
from the checkout, restarts it on crashes and on a daily schedule, applies
`git` updates, and sends alerts. It reads `config/config.py` like every other
run method. The Windows executable and Docker do not need it.

When an update changes files in `supervisor/`, the supervisor restarts itself
right after updating, so the new supervisor code runs without a manual restart.

```sh
cd Twitch-Channel-Points-Miner-v3
python3 supervisor/minerctl.py install   # checks config/config.py, creates .venv, registers the jobs
python3 supervisor/minerctl.py health    # HEALTHY / WARNING / DOWN
python3 supervisor/minerctl.py start | stop | uninstall
```

On Windows, run `.\supervisor\MinerTask.ps1` from an Administrator PowerShell
in the checkout (`-Action Health`, `-Action Stop`, and `-Action Uninstall` also
work). Optional alerts go in `supervisor/miner-alerts.json`; copy
`supervisor/miner-alerts.example.json` and keep the file private. Logs and
status are written to `supervisor-logs/`.
