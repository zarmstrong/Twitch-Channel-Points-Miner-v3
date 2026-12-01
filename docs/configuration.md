# Configuration

[Back to the README](../README.md)

## Configuration sections

| Name | Passed to | Purpose |
|---|---|---|
| `MINER_CONFIG` | `TwitchChannelPointsMiner(...)` | Account, priority, default streamer behavior, logging, notifications, and global runtime options. |
| `STREAMERS` | First argument of `mine(...)` | Ordered streamer logins or `Streamer` objects with per-channel overrides. Use `[]` when relying only on followers or categories. |
| `MINE_CONFIG` | Keyword arguments of `mine(...)` | Followers, blacklist, category discovery, Drops diagnostics, and other mining-session options. Do not include `streamers` here. |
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

`streamer_source_priority` controls which source gets the available viewing
slots first. Its default is configured streamers, followed streamers, ordinary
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

The list sets the order, not which sources run. The miner adds any source
the list leaves out to the end, in the default order above. Then:

- Configured streamers run whenever `STREAMERS` has entries, and categories
  whenever `MINE_CONFIG["categories"]` has entries. To stop either, empty
  that list.
- Followed channels, badge campaigns and wildcard categories follow their
  own `MINE_CONFIG` settings, `followers`, `auto_mine_badge_drops` and
  `wildcard_categories`, whether the list includes them or not. Each runs
  only when its setting is `True`. Badge campaigns also need
  `drop_badge_catalog`, and wildcard categories need
  `category_drops_enabled`. Both are on by default.
- A list that has entries but leaves out `StreamerSource.FOLLOWERS` turns
  off watch streaks for followed channels that aren't in `STREAMERS`. The
  channels are still mined, after the listed sources. Saving the
  dashboard's sources with Followed channels still on keeps it out of the
  list: the save writes the sources dragged above Followed channels and
  lets the miner add the rest. It refuses an order with Followed channels
  first, or with the sources below them out of the default order.

Issue [#443](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/443)
tracks giving every source its own on/off setting.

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

The web config dashboard's "Stream sources" list mirrors this setting: each
row is a source with an on/off checkbox, and rows can be dragged into the
order you want `streamer_source_priority` to end up in. Saving writes both
the enabled sources and their order back to `config.py` in one step. The
Explicit streamers and Categories rows are always on, because nothing but
an empty `STREAMERS` or `categories` list stops them; their rows set only
their order. Turning Followed channels on there also adds
`StreamerSource.FOLLOWERS` to the list. When `streamer_source_priority`
isn't a plain list of `StreamerSource` values, or a source's `MINE_CONFIG`
setting isn't a plain `True` or `False`, or `config.py` uses
or replaces `MINER_CONFIG` or `MINE_CONFIG` after building it (even only to
read it, such as `print(MINE_CONFIG)`), the checkboxes and the
Save button are disabled: edit them in `config.py`. With `drop_badge_catalog` off, the
Badge campaigns checkbox stays off and can't be ticked, and so does the
Wildcard categories checkbox with `category_drops_enabled` off.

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
  source remains loaded under that source.
- Changes to `MINE_CONFIG["categories"]` trigger discovery after the watcher
  detects the edit. Previously discovered channels remain loaded until restart.
- Changes to existing streamer settings, `MINER_CONFIG`, `ANALYTICS_CONFIG`, and
  non-category `MINE_CONFIG` options require a restart.
- Invalid configuration is logged and ignored. The watcher retries after the
  file changes again.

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
