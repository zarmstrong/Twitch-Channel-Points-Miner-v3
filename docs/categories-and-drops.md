# Category-based Drops

[Back to the README](../README.md)

Use `categories` to mine Drops for games without maintaining a fixed list of
streamer usernames. The miner finds configured games with active, incomplete
Drop campaigns, discovers eligible live channels, and adds those channels to the
normal mining session. Categories can be used by themselves or together with
`STREAMERS` and `MINE_CONFIG["followers"] = True`.

Import the category enums (and `ChatPresence` if you want a category-specific
chat policy) before using the examples below:

```python
import logging

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Settings import (
    CategoryCampaignOrder,
    CategorySort,
)

MINE_CONFIG = {
    "categories": [
        "pokemon-go",
        "warframe",
    ],
    "category_limit": 5,
    "category_sort": CategorySort.VIEWERS_DESC,
    "category_campaign_order": CategoryCampaignOrder.EXPIRATION,
    "category_chat": ChatPresence.NEVER,
    "category_log_level": logging.INFO,
    "category_refresh_interval_hours": 6,
}
```

## How category discovery works

At startup, the miner:

1. Reads the configured category values and checks current Drop campaigns.
2. Keeps categories that have an active campaign with an incomplete, eligible
   time-based Drop.
3. Resolves each category to its Twitch game and searches for live channels.
4. Applies the Drops tag, campaign-channel, limit, and sorting rules described
   below.
5. Loads the discovered users as category streamers and subscribes to the same
   relevant Twitch events used for explicitly configured streamers.

If no configured category has an active incomplete campaign, category discovery
is skipped. Explicit `streamers` and downloaded followers are unaffected.

Twitch can stop listing a campaign in the account's inventory as soon as its
last reward is claimed, while channels keep advertising it until it ends. So
that a restart doesn't make such a campaign look unwatched, the miner saves the
Drops it has seen finished (claimed, or fully watched and ready to claim) per
account in `logs/.state/finished_drops.<username>.json`. Each one is kept until
a year after its campaign ends (Twitch can extend a campaign), or for a year
when the miner doesn't know that date. Expired entries are dropped when the
miner starts and whenever the file is next written.

A campaign only the shared Drops list (gist) advertises has no Twitch drop IDs,
so the miner recognises it as finished by its game, campaign name, reward name
and end date. The same file keeps those details for the Drops it captured, so
such a campaign stays finished after a restart whether or not analytics is on.
Each of these entries is kept until a day after its drop ends.

If the file exists but can't be read (for example, another program has it
locked), the miner starts without it and doesn't write it until a later read
succeeds, so the Drops it holds aren't lost. A file that can't be parsed is
renamed to `finished_drops.<username>.json.corrupt` and a new one is started.

Known gaps:

- A drop fully watched but not yet claimed is saved as finished, as the daily
  report counts it captured, so its channel isn't watched for it again. Its
  claim is still sent from the inventory: a saved drop is not taken as an
  accepted claim. The inventory is checked by the thread that syncs campaigns,
  which starts when the miner starts with a channel that claims Drops or adds a
  category or badge Drop channel later. Saved Drops can keep
  every category out of discovery, so that thread also starts when the miner
  restored saved Drops, category Drops are on, `claim_drops` is on in the
  default streamer settings, and no channel found by category or wildcard
  category discovery is being tracked.
- A reward campaign's Drop is saved only once it is claimed or its claim is
  accepted. One that is only claimable counts as finished until the miner
  stops, but is not saved: Twitch can hold the reward until a game account is
  linked, and a saved Drop would keep its channel from being watched for the
  claim once it is. After a restart, the next listing of the group decides
  again. The same goes for its daily-report row: it says captured once the
  minutes are in, but a restart doesn't save it until the Drop is claimed or
  its claim accepted. A row written by an older version is saved as before.
- A repeating reward group numbers its repeats (Drop IDs ending in `#N`), and
  the same file saves each group's numbering once Twitch has listed the group's
  progress, so after a restart the group's next listing carries on from it and
  a repeat keeps its ID. The saved numbering is used only when it fits that
  listing: the group has the same number of repeats, and Twitch's count of
  repeats granted is not below the saved one. Otherwise, or when nothing was
  saved for the group (for example, its campaign has no readable end date), the
  repeats are numbered from Twitch's count alone and can name a different
  repeat than before the restart. A group's numbering is kept until a day after
  its campaign ends.
- The repeats themselves are not saved as finished Drops: after a restart, a
  finished repeat is known again only once Twitch lists the group's progress.

Discovered category channels use the miner's default `StreamerSettings`, except
that `category_chat` can override their chat presence. The blacklist also applies
to discovered channels. If a username is both explicitly configured and found by
category discovery, it remains explicitly configured and keeps its explicit
settings.

### Reward campaigns earned by watching

Twitch also runs reward campaigns (quests), such as a game's launch
celebration, which it lists apart from Drop campaigns. Most are sitewide;
some are tied to one game (see [Quests tied to one
game](#quests-tied-to-one-game)). A category counts as
active for one of these when part of the campaign is earned by watch time in
that category. For example, a campaign may award a badge for watching the
category for an hour on each of six days. The miner then:

- watches a channel in the category until the current repeat's minutes are
  in, claims the reward, and returns when the next window opens;
- leaves out the rewards that need a subscription;
- on a track with two or more lanes, where your account has to pick one,
  mines only the lane you picked on Twitch. The miner reads your pick (it
  logs `Reward track ...: following the lane selected on the account (...)`)
  but never picks or changes a lane itself. Until you pick one, the quest's
  rewards on that track are left out, and the miner logs once that they are
  waiting for a lane to be picked. A lane you change, un-pick or pick
  again on Twitch is followed within about 10 minutes, even when the miner
  has left the quest's categories: it stops watching for the lane you left
  and goes back to a lane you pick again. A reward you already earned on
  the lane you left is still claimed. If reading your pick fails, the
  miner keeps the
  lane it last read and tries again after 30 seconds, waiting twice as long
  after each failure in a row, up to 5 minutes. When it has never read a
  pick for a track, that track's lanes stay left out. A reward on a track
  with a single lane is mined like any other, unless your account picked a
  different lane on that track. The miner counts a track's lanes from the
  rewards Twitch lists for the quest, so if Twitch ever left a lane out (a
  locked one, say), a track with two lanes would look like it has one. Its
  listed lane is then mined unless the miner has read that you picked
  another lane on the track;
- logs when a repeating reward's open repeats can't all be earned before the
  campaign ends (each repeat needs its own window, a day for a daily reward),
  and how many still can;
- shows each repeat as its own drop, for example `Daily Chest (repeat 3 of 6)`.
- names a reward that grants one of several things by what it can hold, for
  example `Sub Badge Chest (one of 3 badges: Welcome 2 Miami, Scored Big,
  Bleed Miami)`, and one that holds a single thing by that thing's name;
- with `drop_badge_catalog` on, checks a reward that holds a single badge
  against the catalog under that badge's name, like any other badge reward,
  so a quest reward that can only give a badge your account already has is
  not mined;
- logs the minutes when they start and at each quarter of the way, for
  example `Launch Celebration - Daily Chest (repeat 3 of 6): 31/60 minutes
  watched`, and `Reward earned: ...` when Twitch counts a reward without a
  claim. The progress bar printed for Drops is not shown for these.

For a sitewide quest, any live channel in the category counts, with the
Drops tag or without. When the category also has a Drop campaign,
Drops-enabled channels are picked first, because they earn both; the others
are used when none is live.

For a quest in a category you list, nothing has to be configured beyond
listing the category. A reward campaign that only asks for subscriptions is
still skipped.

#### Quests tied to one game

Some quests are tied to one game instead of being sitewide. Fallout 76's
World Pets is one: Twitch lists it with `isSitewide: false` and the game.
Such a quest counts only on the channels that take part in it, and not every
channel of the game does. A channel's own Drops tray lists the quest only
where it counts, so the miner goes by the trays it reads:

- a channel takes part when its tray listed the quest in the last 5 minutes.
  The miner reads the tray of each channel it checks for Drops anyway, and
  every tray read counts. A tray that answered without the quest isn't read
  again for that quest for an hour. What the trays said is forgotten after
  an hour;
- a tray that leaves a quest out counts as "not taking part" only when it
  can say so:
  - the miner already knew of the quest when it asked for the tray. A tray
    asked for before the miner learned that a quest had just opened says
    nothing about that quest, even if its answer arrives later;
  - the channel was streaming the quest's game. A tray read while the
    channel streamed another game says nothing about this game's quests, so
    a channel that switches to the quest's game can still be found taking
    part. When the miner doesn't know which game the channel streams, a
    missing quest counts for nothing. For the search below, a channel streams
    a game when the game's Drops-enabled directory lists it or the search's
    live lookup found it in that game: a channel that listed a quest and then
    left for another game is still read, but its tray leaving the quest out
    doesn't keep it from being read again once it is back;
- a tray that answers with no campaign list at all (Twitch sometimes
  withholds it) says nothing: what the miner knew about that channel stays
  as it was, so the channel watched for the quest keeps it;
- the channel holding the Drops watch slot (whatever brought it in: a
  streamer you list, one you follow, Categories, Drop badges or the wildcard
  fallback) keeps the quest while a re-read of its tray fails or is still
  due, for up to an hour after its tray last listed it. A tray read that no
  longer lists the quest ends that at once;
- a channel checked for several campaigns is kept only while one of them can
  still be earned there: a quest its tray no longer lists counts for nothing
  there, like a quest whose rewards all wait for a lane you haven't picked.
  Nor does it count when the minute watcher compares what channels earn for
  the one Drops slot, so a streamer you list or follow that earns another
  campaign of the game never takes the slot of the channel taking part as
  "earning the same Drops".

**The search.** The main loop runs a small search about once a minute. It
looks after each unfinished quest of this kind in a category the miner
covers: one you list, or any category while the wildcard fallback runs
(`wildcard_categories` or `wildcard_quests`, see
[Quests outside your categories](#quests-outside-your-categories)). A quest
needs the search when no channel taking part is live, or when its progress
must be read again, for example after you pick a lane on one of its tracks.
Otherwise the search sends no request at all. A channel taking part is live
when its tray listed the quest in the last 5 minutes and it is live in the
game. The game's Drops-enabled directory, as the search last loaded it,
settles that for the channels it lists. A channel it leaves out isn't taken
as offline, even when the miner got the whole directory: the directory lists
only channels with the Drops tag, and a quest needs no tag. It can also come
back incomplete: a later page fails, the miner stops after 5 pages, or
Twitch reorders it between pages and skips channels. So the search looks the
channels taking part that the directory left out up live on Twitch's API,
all of them in one request per run (not counted in the 4 tray reads below),
and counts each one live only when it is streaming that game. When that
lookup fails, a channel whose tray listed the quest in the last 5 minutes
counts as live.

- each run reads at most 4 trays, shared in turn between the quests that
  need them, with the first turn moving on every run, so no quest can take
  them all;
- it reads the channels known to have listed the quest first, then the
  first 30 channels of the game's Drops-enabled directory in Twitch's order.
  It skips your blacklisted channels (they never count as taking part), and
  channels whose tray answered without the quest in the last hour. A channel
  read while it wasn't known to stream the quest's game, whose tray left the
  quest out, is skipped for that quest until the directory lists it or the
  live lookup finds it in the game, for up to an hour. The directory is
  loaded at most once a minute;
- while no live channel takes part and some of those channels are still
  unread, the quest is searched again the next minute, so the search works
  down the list 4 channels a minute;
- the search waits 10 minutes before it looks at the quest again when a tray
  read for it fails, when the game's directory fails to load (a directory
  page that isn't the game's counts as failing), or when no channel is left
  to read. A game nobody streams costs one directory load every 10 minutes.
  A channel whose read failed is passed over the next time, so the search
  moves on to the channels after it. A tray with no campaign list is passed
  over the same way for 10 minutes, but the quest doesn't wait for it: the
  search goes on with the other channels the next minute. A directory that fails to load never
  makes a channel count as offline. Neither does a failed live lookup, which
  also has the search wait 10 minutes;
- after its reads, each run looks at every quest it looks after, including
  one waiting after a failure: a tray read for one quest records what the
  tray says of all of them. When a quest has a live channel taking part that
  the miner isn't tracking, the search asks for a category refresh, so the
  miner can watch it. It asks at most once every 10 minutes per quest, and
  keeps asking while that channel is live and still not tracked: a refresh
  that didn't add it (a lookup failed, or the wildcard fallback stood down
  because your own categories had channels) is followed by another 10
  minutes later. The refresh it asks for is made even with
  `category_refresh_interval_hours` set to `0`, as a one-time refresh: the
  channels taking part are watched only once a refresh adds them. The search
  runs after any category refresh due in the same pass of the main loop, so
  it sees the channels that refresh added and doesn't ask for another;
- a quest that a listing names as tied to a game in a category the miner
  covers (the campaign sync reads the listings, for example, when a quest
  opens while the miner runs) is looked after only once a category refresh
  has stored it. Until one has, the search asks for that one-time refresh
  too, unless a newer listing's explicit requirements say it no longer asks
  for watch time (a subscription-only update, for example). The newest
  request wins; missing requirements do not change that answer. It asks
  at most once every 10 minutes per quest, also with
  `category_refresh_interval_hours` set to `0`. That ask counts as the
  quest's ask, so a channel taking part that the search finds right after
  the quest is stored waits for the rest of those 10 minutes;
- the category refresh reads no tray for these quests. It publishes the
  channels taking part as the quest's only allowed channels, including the
  Drops-slot channel kept as above. For publishing, a channel counts when its
  tray listed the quest in the last 30 minutes (not 5), with no newer tray
  read leaving it out, and it is still live in the game as above: the
  refresh does its inventory, listing and detail work first, which can take
  longer than 5 minutes, and a channel the search found would otherwise
  never be added. Once a channel is tracked, the miner reads its tray every
  couple of minutes as it checks it for Drops, and picking it to watch still
  needs a listing from the last 5 minutes. The refresh looks the published
  channels up live even when the
  game also runs a Drop campaign and they are missing from its Drops-enabled
  directory: a quest needs no Drops tag. With none, the quest is skipped
  with the reason `no_participating_channel`, and the miner logs once that
  it isn't watching for it, with the reason: no tray read lists it, the
  channels whose tray lists it are offline or not streaming the game, or
  they are blacklisted (`Reward campaign "World Pets" is tied to Fallout 76
  and no live channel found takes part in it (no Drops tray read lists it);
  ...`);
- the quest's progress comes only from those trays, never from other
  channels of its category.

**What the listings decide.** The miner learns which quests are tied to a
game from every account-wide listing it reads: the Drops dashboard and the
quest listing (read by a category refresh, by
`print_open_drop_campaigns_on_load`, and by the campaign sync, which reads
the quest listing too when the dashboard's answer carries no quest list:
its fallback query asks for none, or Twitch withholds the list).
So a channel you list or follow has its tray read the quest as a quest even
with Categories off.

- the newest listing decides, by when it was sent (a retried request counts
  from the retry). When Twitch turns a game-tied quest sitewide, any channel
  of its category counts again, and a tray that still names the game reads
  it as a sitewide quest, its progress kept. Turned the other way, the quest
  is tied to the game at once;
- a listing that leaves a quest out says nothing about it: what the miner
  learned is kept until a newer listing says otherwise, or until a day after
  the quest ends;
- a reward of the quest that names no category counts in the quest's game.
  When part of such a reward fails to load, Twitch's answer counts as
  incomplete, not as a reward open to every channel;
- a reward waiting to be claimed is claimed like any other quest reward. A
  game code reward of such a quest (World Pets' is one) was seen claimed on
  Twitch while the tray still said no game account was linked, so the tray
  alone never makes the miner ask you to link one. When Twitch answers the
  claim itself saying the game account isn't linked, the miner warns you
  once to link the account, doesn't count the reward as claimed, and sends
  the claim again by itself six hours later (channel listings in between
  don't send it sooner). When the reward can be claimed for less time than
  that (the quest ends, or its next repeat opens, sooner), the claim is sent
  again 5 minutes before then instead, but no sooner than 10 minutes after
  Twitch's answer, so you have time to link. If even 10 minutes would be too
  late, it is sent again a minute before the end (and no sooner than a
  minute after the answer). Once the account is linked, that next try claims
  it.

**Known limitations.**

- New channels are found only in the game's Drops-enabled directory (the
  channels with the Drops tag). A channel that takes part without the tag is
  used once the miner already knows it takes part, for example because it is
  a channel the miner watches or checks anyway, but the search doesn't find
  it on its own. Twitch's own reward listing works from that directory too.
- If a channel switches games in the few seconds between the search
  confirming its game and reading its tray, the tray can come back without
  the quest, and that channel can then be skipped for that quest for up to
  an hour.

#### Quests outside your categories

Many quests count in broad categories such as Just Chatting that you may not
list. By default a quest is mined only through a category in `categories`.
Set `MINE_CONFIG["wildcard_quests"] = True` to also look for channels in the
categories of quests outside your list. It is off by default and works as a
narrow [wildcard category fallback](#wildcard-category-fallback):

- it only fills capacity the `categories` pass leaves idle. While a
  configured category has a live eligible channel, quests outside your list
  wait;
- the channels it finds are wildcard channels: they use the
  `StreamerSource.WILDCARD_CATEGORIES` tier (lowest by default) and the
  `wildcard_category_limit`, `wildcard_category_streamer_limit` and
  `wildcard_category_pin_active` limits;
- it needs `category_drops_enabled`, as the wildcard fallback does;
- with `wildcard_categories` on it changes nothing, because that fallback
  already includes quest categories;
- a category counts only while a quest still has something to watch for in
  it (an unfinished quest reward that counts there). A finished quest
  doesn't keep it, even when the category also runs a Drop campaign. With
  `drop_badge_catalog` on, a badge reward the miner skips (one you already
  own, or one not earned by watching) doesn't count either;
- a quest whose progress no channel has reported yet (only Twitch's
  reward-group lookup answered for it) doesn't count either, so this pass
  doesn't look for a channel for it. It counts once a channel the miner
  already checks, for example one in a category from `categories`, lists the
  quest's progress;
- a channel found for a quest can also earn a Drop campaign of that category
  that it is eligible for, as any category channel does.

Turning `wildcard_categories` off while `wildcard_quests` stays on retires the
wildcard channels as soon as the change is applied, as turning the fallback
off does. When `categories` leaves capacity idle in that refresh, the
quest-only pass runs and keeps or finds the channels of quest categories;
otherwise they come back at the first refresh that runs it. A wildcard
channel whose category that quest-only pass couldn't check (a Twitch lookup
failed) is kept until a later refresh retires it: one where the quest-only
pass checks it and doesn't find it in a quest category, or doesn't run.

## Category configuration reference

| Option | Default | Description |
|---|---:|---|
| `categories` | `[]` | Category names, slugs, URLs, or category/streamer selectors to discover. |
| `category_drops_enabled` | `True` | Require the live channel to have a `DropsEnabled` tag. This also affects campaign eligibility checks. |
| `category_limit` | `30` | Maximum channels returned by a normal category search. Values below 1 behave as 1. Restricted campaign discovery may select up to 20 live channels per campaign instead. |
| `category_sort` | `CategorySort.VIEWERS_DESC` | Determines how normal category search results are selected and ordered. Enum values and equivalent strings are accepted. |
| `category_campaign_order` | `CategoryCampaignOrder.ORDER` | Preserves configured category order or prioritizes the nearest viable campaign deadline. |
| `category_chat` | `None` | Chat policy for category-discovered streamers. `None` inherits the default streamer setting. |
| `category_log_level` | `logging.INFO` | Severity used for category discovery and refresh messages. |
| `category_refresh_interval_hours` | `6` | Hours between campaign/channel refreshes. Positive values have a 30-minute minimum; `0` disables refresh, except the one-time refresh the [game-tied quest search](#quests-tied-to-one-game) asks for when it finds a channel taking part, or a listed quest no refresh has stored yet. |
| `drop_progress_stall_minutes` | `10` | Rotate to another eligible category channel when authenticated Drop progress remains unchanged for this many minutes. A quest's progress is read from channel listings and trays, so it counts as unchanged only up to the last read that reported it: while those reads fail or leave the quest out, its channel is not rotated on older minutes. The minimum is `5`; `0` disables stall detection. |
| `drop_pick_stickiness_minutes` | `15` | Keep watching the currently picked drop channel unless another eligible campaign's deadline is at least this many minutes closer, the channel goes offline, its campaign finishes/ends, or the in-progress drop can no longer complete before its campaign deadline. While the in-progress drop can still finish in time, the pick is held even past the margin. `0` disables stickiness (always switch to the soonest-expiring campaign). |
| `watch_status_interval_minutes` | `15` | The *Watching for points* status line is logged only when the watched streams, their watch reasons, or their Drop campaigns change. An unchanged line is repeated after this many minutes as a sign of life; `0` logs it only on change. Repeats in between are logged at `DEBUG`, so a file log at `file_level=logging.DEBUG` keeps the full timeline. |
| `watch_streak_max_minutes` | `20` | Stop prioritizing a pending watch streak that Twitch hasn't confirmed after this many minutes in a watch slot per broadcast, so it no longer bypasses `points_limit` or holds a slot. Kept between `11` and `60`. Applies after a restart. See [Watch streaks](watch-streak.md#unconfirmed-streaks). |
| `watch_streak_retry_rounds` | `1` | How many times an unconfirmed streak gets the `watch_streak_max_minutes` budget per broadcast, with a 30-minute rest between rounds. `1` gives it up after the first; accepts `1` to `10`. Above `1`, a broadcast still live 24 hours after the first round gets a new series if the streak was given up. Applies after a restart. See [Retry rounds](watch-streak.md#retry-rounds). |
| `watch_pause_schedule` | `None` | A daily window in which the minute watcher stops: no minute-watched posts, no new stream segment polls and no channel selection, and every channel leaves its watch slot (History and the dashboard show nothing watched; the pause counts neither as watch time nor toward a Drops stall): `{"start": "01:00", "end": "07:00", "time_zone": "Europe/Berlin"}`. `start` and `end` are `HH:MM` (`end` excluded); a window whose end is before its start crosses midnight. Without `time_zone` it follows the machine's local time; an IANA name needs the time zone database (on Windows, the `tzdata` package). The bonus claim, prediction and Drop claim handlers keep running, though Twitch decides what an account that sends no watch events is still offered. A value that can't be read is logged and gives no pause. Applies after a restart. |
| `watch_event_transport` | `"gql"` | How minute-watched events are sent: `"spade"` posts them to the channel's spade URL, `"gql"` uses Twitch's `sendSpadeEvents` GQL mutation. See [Watch event transport](settings.md#watch-event-transport). |
| `push_transport` | `"pubsub"` | The Twitch socket live events (bonus claims, raids, predictions, stream up and down) arrive on: `"pubsub"` or `"hermes"`, the one Twitch's web client uses. Applies after a restart. See [Push transport](settings.md#push-transport). |
| `category_drops_override_streamers` | `False` | Twitch counts Drops progress on only one channel at a time, so the miner watches a single Drops stream (category, wildcard, badge, or a configured/followed streamer with an active Drop), chosen by `streamer_source_priority`, and fills the other slot with a points-only stream. When `True`, a configured or followed streamer's Drops for a game that is not in `categories` rank below every discovered Drops stream, even if `STREAMERS`/`FOLLOWERS` rank higher. |
| `drop_badge_catalog` | `True` | On startup, classify rewards from the shared Drops gist against the shared Twitch badge catalog and persist the result in the config directory. |
| `drop_badge_refresh_interval_hours` | `1` | Hours between checks for new campaigns. Positive values have a one-hour minimum; `0` keeps the startup check but disables periodic checks. |
| `auto_mine_badge_drops` | `False` | Automatically add live channels for active, unearned watch-time badge campaigns. |
| `badge_drop_streamer_limit` | `1` | Live candidates added for each eligible all-channel badge campaign. Accepts `1` or `2`; restricted campaigns use their listed channels. |
| `track_category_streamer_points` | `False` | Include point earn/spend events from category-only streamers in balance tracking and analytics. Explicit streamers are always tracked. |
| `drop_item_art` | `False` | Store and display Drop item artwork URLs in Drops analytics. |
| `print_open_drop_campaigns_on_load` | `False` | Log all open Drop campaigns during startup. Useful for checking category names and campaign dates. |
| `scrape_drop_progress_on_load` | `False` | Read inventory Drop progress immediately at startup. Required for accurate per-session Drop progress in the graceful-shutdown report. |
| `log_drop_checks` | `False` | Enable verbose Drop GraphQL/inventory diagnostics. Leave disabled unless troubleshooting. |

## Category input formats

The preferred input is the lowercase slug from a Twitch directory URL:

```python
categories=[
    "pokemon-go",  # Preferred Twitch slug
    "Pokémon GO",  # Twitch display name
    "https://www.twitch.tv/directory/category/pokemon-go?filter=drops",
    "https://twitchdrops.app/game/pokemon-go",
]
```

Category matching is case- and accent-insensitive, so `Pokémon GO`, `Pokemon GO`,
and `pokemon-go` resolve to the same category. A Twitch URL is useful when the
display name is ambiguous. A twitchdrops.app game URL is useful when its slug
differs from Twitch's slug.

To require one particular live streamer, append its login after a pipe (`|`):

```python
categories=[
    "Call of Duty: Warzone|streamer-name",
    "[Pokémon GO]|[@another-streamer]",
]
```

The optional brackets and leading `@` are removed. The pipe is the separator so
punctuation in names such as `Call of Duty: Warzone` remains safe. The forced
streamer is accepted only when they are live in the requested category and, when
`category_drops_enabled=True`, have the `DropsEnabled` tag. A forced selector is
not supported on a URL; use the category name or slug form.

## Channel selection and sorting

`category_sort` accepts a `CategorySort` member or its string value:

| Value | Selection behavior |
|---|---|
| `ORDER` | Keep Twitch's API order. |
| `VIEWERS_DESC` | Highest viewer count first. This is the default. |
| `VIEWERS_ASC` | Lowest viewer count first. |
| `STARTED_AT_DESC` | Most recently started streams first. |
| `STARTED_AT_ASC` | Longest-running streams first. |
| `RANDOM` | Shuffle the eligible candidates. With Drops enabled, a channel already tracked for the category (or badge Drop game) is kept while Twitch's Drops-enabled directory still lists it and it is still live in that game; only free places are drawn at random. |

For `ORDER` and `VIEWERS_DESC`, the miner requests enough eligible results to
fill `category_limit`. Other sorts inspect a wider candidate window—up to three
times the limit, capped at 300—before selecting the final results. An invalid
sort value falls back to `VIEWERS_DESC`.

Twitch restricts effective watching capacity; adding many discovered channels
does not mean all of them accrue progress simultaneously. Use a modest
`category_limit`, campaign ordering, and the project's normal priority settings
to keep the active set useful. See [Limits](../README.md#limits).

## Campaign filtering and ordering

With `category_drops_enabled=True`, the miner requires a Drops-enabled live
channel and filters categories using eligible Drop campaign information. Set it
to `False` only when you intentionally want live channels from a category even
without the Drops tag.

Campaigns that Twitch reports as completed are excluded from active category
discovery. For badge rewards, the miner also checks the authenticated account's
full available badge inventory. This prevents an already-earned badge campaign
from keeping a category active when the normal Drops inventory omits that
reward.

`CategoryCampaignOrder.ORDER` preserves the order in `categories`.
`CategoryCampaignOrder.EXPIRATION` prioritizes categories whose viable campaigns
expire soonest, helping time-sensitive Drops get selected first. With `ORDER`
selected, the web config dashboard's "Configured categories" list can be
reordered by dragging rows, same as `STREAMERS`.

If Twitch's campaign sources do not list any campaign for a configured game, the
miner uses the shared `twitch-drops.json` gist as a third-priority fallback.
Restricted campaign channel lists are checked in full for live users
while the campaign is active. Shared logins eligible for multiple active
campaigns are checked first. The miner selects up to 20 live channels per
restricted campaign and checks remaining channel lists in standby batches only
when a campaign has not reached that target.

The miner signs in as Twitch's TV client. Twitch does not return the Drops
dashboard or full campaign details to that client, so the miner reads campaigns
from your inventory, the campaigns that live channels list, and the shared
gist. When Twitch withholds every campaign's details, the miner logs one
warning per run.

## Refresh behavior

The miner periodically rechecks configured categories for new campaigns and live
replacement streamers. `category_refresh_interval_hours` defaults to 6 hours,
has a minimum of 30 minutes for any positive value, and adds a random delay of
20 seconds to 5 minutes. During active restricted-campaign discovery, the miner
may temporarily refresh as often as every five minutes to work through standby
channel batches. Set the value to `0` to disable all periodic category checks.

Refreshes add newly discovered streamers but do not remove channels that were
loaded earlier. Restart the miner to fully discard stale or removed category
streamers. In Docker/config mode, changing `MINE_CONFIG["categories"]` triggers
discovery after the configuration watcher detects the edit; other category
options require a restart. See [Configuration reload limitations](configuration.md#configuration-reload-limitations).

The Drop badge catalog runs independently of category discovery. Its startup
check begins in a background thread after normal miner setup completes, and it
checks hourly thereafter by default. It reads normalized campaign and badge data
from the `twitch-drops.json` and `twitch-badges.json` gists. The game signature
is compared with the saved state, so only new or changed campaign data is
processed. Full Twitch badge records, game snapshots,
classifications, and historical campaign records are stored in
`drop_badge_catalog.json` beside `config.py`. Rewards confirmed by Twitch are
marked `BADGE`; unmatched rewards remain `UNKNOWN` rather than being assumed not
to be badges.

Both gists are published by
[Twitch-Channel-Points-Miner-v3-Scraper](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3-Scraper).
To use your own scraper instance or a mirror, set `TCPM_DROPS_GIST_URL` and
`TCPM_BADGES_GIST_URL` to the raw JSON URLs in your shell or Docker environment.
The defaults remain the shared gists. Leading and trailing spaces are trimmed;
empty values use the defaults, and invalid or non-HTTP(S) URLs are ignored with
a warning. Changing the badge URL refreshes the cached badge catalog on its next
check, even if the old cache has not expired.

Set `auto_mine_badge_drops=True` to use that catalog to add eligible live
channels automatically. The feature only considers active watch-time campaigns,
skips badges already available to the authenticated account, honors `blacklist`,
and uses `category_chat` and `category_sort`. Subscription-only rewards are not
added because watching cannot earn them. Automatically selected streamers always
have `claim_drops=True`. This feature is disabled by default.

## Wildcard category fallback

`wildcard_categories` is a separate opt-in fallback for when `categories`
leaves watch capacity idle this cycle -- either because `categories` is
empty, none of your configured categories currently have an active
incomplete campaign, or one does but produced zero live matching channels
right now (a real campaign with nobody streaming it isn't useful capacity
either). Once that happens, and only then, the miner discovers live channels
for *every other* category with an active incomplete Drop campaign -- filling
otherwise idle watch capacity without you having to enumerate every game
yourself. If a long `categories` list yields at least one live streamer this
cycle, wildcard stands down even if most of the list was campaign-free --
the trigger is "did the preferred pass produce anything to watch," not "was
every single configured category checked off."

Wildcard candidate discovery merges Twitch's account-scoped campaign data with
the bundled external Drops catalog because Twitch can omit public campaigns from
the account response. Twitch remains authoritative for every game it does
expose, so a completed or ineligible Twitch campaign is never resurrected by the
external catalog. Games found only in the external catalog are provisional: a
selected live channel must advertise the matching campaign through Twitch before
the miner permits it into the watch pool. The remaining candidates are ranked by
their earliest incomplete Drop deadline before the wildcard limit and pinning
rules are applied.

```python
MINE_CONFIG = {
    "categories": ["warframe", "diablo-iv"],
    "wildcard_categories": True,
    "wildcard_category_limit": 10,
    "wildcard_category_streamer_limit": 1,
    "wildcard_category_pin_active": True,
}
```

| Option | Default | Description |
|---|---:|---|
| `wildcard_categories` | `False` | Enable the fallback. Only activates once the preferred `categories` pass produces zero live streamers this cycle. |
| `wildcard_category_limit` | `10` | Maximum distinct wildcard categories added per refresh cycle. With `wildcard_category_pin_active=True`, an already-tracked wildcard category doesn't count against this cap, so the effective tracked count can exceed it -- that throttles new additions only, it does not cap the total. |
| `wildcard_category_streamer_limit` | `1` | Live channels pulled per wildcard category. Kept small by default since this is best-effort filler, not a curated list. |
| `wildcard_category_pin_active` | `True` | Keep an already-tracked wildcard category even if a re-sort by campaign expiration pushes it out of the top `wildcard_category_limit`, as long as its campaign is still active. Prevents pointlessly retiring and re-picking a streamer between refreshes. Set to `False` for a strict top-N-by-expiration set every cycle. |
| `wildcard_quests` | `False` | With `wildcard_categories` off, run the same fallback for the categories of quests (reward campaigns earned by watching) outside `categories` only, with the limits above. Changes nothing while `wildcard_categories` is on. See [Quests outside your categories](#quests-outside-your-categories). |

This is its own `StreamerSource.WILDCARD_CATEGORIES` priority tier -- see
[MINER_CONFIG](configuration.md#miner_config) -- independent from `StreamerSource.CATEGORIES`.
It defaults to the lowest priority (after `BADGES`) precisely so that
wildcard-discovered streams never compete for a watch slot ahead of your
curated `categories` list or `auto_mine_badge_drops` the moment they're
found; they only ever fill slots those sources leave unused. Reorder
`streamer_source_priority` if you want it ranked higher.

Wildcard-discovered channels use the miner's default `StreamerSettings` (no
chat by default), honor `blacklist`, and use `category_chat`/`category_sort`
like normal category discovery. Twitch only accrues Drops progress on one of
the (up to two) watched streams regardless of source, so the miner watches at
most one discovered ("not explicitly configured") Drops stream per cycle in
total across `categories` and the wildcard fallback combined -- a preferred-
category pick wins that shared slot over a wildcard one whenever both qualify
in the same cycle, freeing the wildcard candidate's slot for an explicit or
followed streamer instead of wasting it on a second stream that can't accrue
progress anyway.

## Category logging and analytics

`category_log_level` controls category discovery and refresh records separately
from unrelated logs. For example, `logging.DEBUG` lets category diagnostics pass
an `INFO` console threshold without turning on global debug output. Use
`log_drop_checks=True` only for deeper Drop API/inventory debugging because it
can produce substantially more output.

By default, point balance events from category-only streamers are ignored to
avoid noisy or misleading analytics across transient channels. Set
`track_category_streamer_points=True` to include them. A streamer that is also in
the explicit `streamers` list is always tracked. `drop_item_art=True` enriches the
Drops analytics table with item artwork, while `scrape_drop_progress_on_load=True`
populates current inventory progress at startup.

## Category examples

Prioritize the closest-expiring configured Drop campaigns, preferring
lower-viewer channels and never joining their chats:

```python
MINE_CONFIG = {
    "categories": ["warframe", "diablo-iv", "the-elder-scrolls-online"],
    "category_limit": 3,
    "category_sort": CategorySort.VIEWERS_ASC,
    "category_campaign_order": CategoryCampaignOrder.EXPIRATION,
    "category_chat": ChatPresence.NEVER,
    "category_drops_enabled": True,
}
```

Mix permanent streamers, followers, and category discovery:

```python
STREAMERS = ["favorite-streamer"]
MINE_CONFIG = {
    "followers": True,
    "blacklist": ["blocked-streamer"],
    "categories": ["arc-raiders", "warframe|preferred-streamer"],
    "category_limit": 5,
    "track_category_streamer_points": True,
}
```

## Category troubleshooting

| Symptom | What to check |
|---|---|
| No category streamers are loaded | Confirm the game has an active, incomplete campaign and try its Twitch directory URL. Enable `print_open_drop_campaigns_on_load=True` to inspect detected campaigns. |
| A category with a reward campaign (quest) stops being watched | A repeating reward is earned once per window, usually a day. The miner leaves the category when the current repeat is earned and returns when the next window opens. Subscription rewards in the same campaign are never mined. |
| A live channel is skipped | With `category_drops_enabled=True`, it must have the `DropsEnabled` tag. Restricted campaigns may also require the channel to be on the campaign's allowlist. |
| A channel is skipped with "the account is banned in this channel" or "timed out" | Twitch reports that your account is banned or timed out there. A timed-out channel comes back when the timeout ends; a lifted ban is noticed within 6 hours. |
| A forced streamer is skipped | Confirm the login is live, streaming the requested game, and has the Drops tag when required. |
| The chosen channels are unexpected | Check `category_sort`, `category_limit`, category order, and `CategoryCampaignOrder`. Restricted campaign allowlists take precedence over a normal category search. |
| A removed category still affects selection | Refresh only adds streamers; restart the miner to remove already-loaded category channels. |
| Category messages are missing | Set `category_log_level=logging.INFO` or `logging.DEBUG` and ensure the logger/console threshold permits that level. |
| Analytics omit channel point changes | Set `track_category_streamer_points=True`; it defaults to `False` for category-only channels. |
| Wildcard categories never activate | They only run once the preferred `categories` pass produces zero live streamers this cycle -- a long `categories` list with even one currently-live match will keep wildcard standing down. Confirm `wildcard_categories=True`, and check whether any configured category currently has a live matching channel, e.g. via `print_open_drop_campaigns_on_load=True` and `category_log_level=logging.DEBUG`. |
| A wildcard channel keeps getting swapped out | Set `wildcard_category_pin_active=True` (the default) so an already-tracked wildcard category isn't dropped just for falling out of the top `wildcard_category_limit` on a re-sort. |

A channel eligible for both `auto_mine_badge_drops` and
`wildcard_categories` at once is claimed by whichever source
`streamer_source()` checks first -- badges, then wildcard, then ordinary
category discovery -- independent of `streamer_source_priority`, which only
governs watch-slot arbitration once a streamer already has a source.
