# Settings

[Back to the README](../README.md)

Most settings are documented inline in [config.example.py](../config.example.py).
The `priority` option controls which eligible streamers receive the available
watch slots. It accepts one `Priority` value or an ordered list. Include at least
one fallback such as `ORDER`, `POINTS_ASCENDING`, or `POINTS_DESCENDING`; using
only `STREAK`, for example, leaves no selection rule after available streaks have
been handled.

Available values:
 - `STREAK` - Catch the watch streak from all streamers
 - `FAVORITE` - Prioritize streamers with `StreamerSettings(favorite=True)`
 - `DROPS` - Claim all drops from streamers with drops tags enabled
 - `SUBSCRIBED` - Prioritize streamers you're subscribed to (higher subscription tiers are mined first)
 - `ORDER` - Following the order of the list
 - `POINTS_ASCENDING` - On top the streamers with the lowest points
 - `POINTS_DESCENDING` - On top the streamers with the highest points

Priorities can be combined in order. Avoid contradictory fallback rules such as
`ORDER` and `POINTS_ASCENDING` in the same list.

Set `points_limit` in `StreamerSettings` to stop watching a streamer once its
channel-points balance reaches that value. A pending watch streak can bypass the
limit until Twitch confirms the streak, so its reward is not missed, for at most
`watch_streak_max_minutes` (default 20) minutes in a watch slot per broadcast.
`watch_streak_retry_rounds` (default 1) can give an unconfirmed streak that
budget again after a 30-minute rest; see
[Retry rounds](watch-streak.md#retry-rounds).
Set `favorite=True` per streamer and include `Priority.FAVORITE` to reserve
watch slots for favorites first.

See [Watch streaks](watch-streak.md) for the pending-streak checks, logical
streams, and the `streak_only` option.

## Stream sources

Each stream source has its own on/off setting in `MINE_CONFIG`:
`streamers_enabled` (Explicit streamers, on when missing), `followers`,
`categories_enabled` (Categories, on when missing), `auto_mine_badge_drops`
and `wildcard_categories`. `MINER_CONFIG["streamer_source_priority"]` is a
separate setting that only orders the sources: a source it leaves out still
runs, after the listed ones. `MINE_CONFIG["followers_watch_streak"]` decides
whether followed channels that aren't in `STREAMERS` get watch streaks. See
[Stream sources](configuration.md#stream-sources) for the details, the
dashboard's switches, and how older configurations are upgraded.

Channels where your account is banned or timed out are skipped for both
points and Drops. This covers configured streamers, followed channels and
discovered channels alike. The miner checks each live channel when it first
considers it, then every 30 minutes, every 6 hours for a permanent ban, and
again when a timeout ends. Each change is logged once at INFO. If a check
fails, the channel keeps its last known state and is not treated as banned.

## Watch event transport

Watch-time points and watch streaks are earned by sending Twitch a
minute-watched event for each watched stream about every 20 seconds.
`MINE_CONFIG["watch_event_transport"]` chooses how they are sent:

- `"gql"` (default): sent through Twitch's `sendSpadeEvents` GQL mutation,
  the way Twitch's web client sends them. It doesn't need the spade URL, so
  the channel page isn't fetched for one. A failed request isn't retried;
  the next one goes out with the next event. Like every GQL request, an HTTP
  401 answer is taken as an expired login and starts a new sign-in.
- `"spade"`: posted to the channel's spade URL, as in earlier releases.
  A stream is skipped until its spade URL has loaded.

Twitch accepts both with status 204 even when it credits nothing, so the miner
also watches what it is paid: see
[When Twitch stops crediting watch time](watch-streak.md#when-twitch-stops-crediting-watch-time).
In a [live comparison on December 14, 2026](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/pull/568#issuecomment-7717885526)
using this miner's TV login, the same account watched the same two channels for
one hour with `"gql"`, then one hour with `"spade"`. Each transport had 356 watch
events accepted and earned 12 `WATCH` payouts per channel during its hour.
There were no spade posts during the `"gql"` hour.

A separate [Android-login run on December 17, 2026](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/564#issuecomment-7819726742)
used `"gql"` for **12 hours 21 minutes**, ending early at the owner's request
rather than completing the planned 24 hours. It recorded 4,002 accepted GQL
watch-event replies, 172 `WATCH` payouts across six channels, and five
`WATCH_STREAK` payouts. No GQL send failures, HTTP 401s or uncredited-watch
warnings were observed; seven PubSub connection resets were logged.
Twitch-reported Drop progress reached four watch-time thresholds with the
normal HLS segment watcher still active. This verifies Drop progress with
`"gql"` selected, not that GQL events alone are sufficient for Drops or that
items were delivered in-game.

These observations demonstrate WATCH crediting with both login types in
those runs, not a guarantee of long-term reliability. The Android run changed
channels and was not a matched-channel A/B; its first payout may include time
from the preceding spade session. Neither run included a control without
watch events, and the Android run did not exercise token-expiration or
reauthentication failures.

Omitting the option selects `"gql"`. Configuration migration inserts `"gql"`
only when the option is missing; existing explicit `"spade"` and `"gql"`
choices are preserved, including `"spade"` written by an earlier migration.
To opt back into spade, set `MINE_CONFIG["watch_event_transport"]` to `"spade"`.
Other values are logged as an error and `"gql"` is used. A change applies after
a restart.

## Push transport

Twitch pushes live events to the miner: points earned, bonus claims, raids,
predictions, moments, claimable Drops, community goals, and streams starting
and ending. `MINE_CONFIG["push_transport"]` chooses the socket they arrive on:

- `"pubsub"` (default): the PubSub socket (`pubsub-edge.twitch.tv`), as in
  earlier releases. Twitch shut PubSub down for third-party apps in April 2025.
  It still answers the miner, but could stop without notice.
- `"hermes"`: the socket Twitch's web client uses (`hermes.twitch.tv`). It
  carries the same topics and messages. The miner puts up to 100 topics on one
  Hermes connection, and up to 50 on a PubSub one.

If Hermes refuses a topic, stops sending it or doesn't answer, the miner
replaces that connection once a topic has been missing for more than 10
minutes. Its topics (up to 100) then get no events for about a minute. An
account topic refused because of the login doesn't cause this.

The miner doesn't switch between them by itself. With either one, it falls back
to [checking for bonuses itself](logs.md#bonus-claims-without-pubsub) when the
socket can't deliver bonus claims.

`"hermes"` is opt-in because it has been tested less. In
[side-by-side runs on December 24, 2026](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/565#issuecomment-8040324126),
with both the TV and the Android login, every compared message arrived on both
sockets with the same text: points earned, bonus claims, raids, channel
predictions, community points channel updates, view counts, ads and stream-down.
Hermes also accepted the topics for claimable Drops, the account's own
predictions and moments, but no such event happened during those runs.

Other values are logged as an error and `"pubsub"` is used. A change applies
after a restart.

## Android login

By default the miner logs in as Twitch's TV app. Twitch withholds some Drops
data from that app: the Drops dashboard and campaign details come back empty,
so the miner works from your inventory, channel listings and a shared campaign
list instead. Set `"android_login": True` in `MINER_CONFIG` (or tick **Log in as
the Android app** in the dashboard's **Twitch login** box) to log in as Twitch's
Android app, which gets the full dashboard and campaign details, including
channel allow-lists. Watch time, drop progress, drop claims and channel points
have been verified to work under this login; predictions, raids and moments use
the same requests but have not yet been tested under it.

The Android app has no activation code, so the first start asks you to sign
in through a browser:

1. While signed in to Twitch as your miner account, open
   `https://id.twitch.tv/oauth2/authorize?client_id=kd1unb4b3q4t58fwlpcbzcbnm76a8fp&response_type=token&redirect_uri=https://www.twitch.tv/`
2. Twitch approves its own app without showing a page and redirects to
   `https://www.twitch.tv/#access_token=...`, then hides that address. Copy it
   from your browser history, or from the `Location` header of the `authorize`
   request in the developer tools' **Network** tab (turn on **Preserve log**
   before opening the link).
3. Paste it at the miner's prompt. A bare token also works.

Without a console to paste into (Docker, the Windows app, or a background
service), put the redirect URL in the `TWITCH_ANDROID_LOGIN` environment
variable instead. The miner checks that the token was issued to the Android app
and belongs to the configured username, then saves it as
`cookies/<username>-android.pkl`. The TV login's `cookies/<username>.pkl` is
kept, so switching back is a matter of turning the setting off. If Twitch later
rejects the saved token, the miner deletes that cookie file and asks again, so
replace an old `TWITCH_ANDROID_LOGIN` value with a fresh redirect URL.

> [!WARNING]
> This token is a full-access login to your Twitch account that does not
> expire. Keep the cookie file and the environment variable private. To revoke
> it, delete the cookie file and send the token to
> `https://id.twitch.tv/oauth2/revoke` with `client_id=kd1unb4b3q4t58fwlpcbzcbnm76a8fp`,
> or change your Twitch password.

Like the TV login, this impersonates an official Twitch app. Twitch could change
or block it at any time.

Thanks to [klept0](https://github.com/klept0) for testing this login live and
implementing it.

## LoggerSettings

| Key | Type | Default | Description |
|---|---|---|---|
| `save` | bool | `True` | Save logs to rotating files. |
| `less` | bool | `False` | Use compact log formatting and shorter messages. |
| `console_format` | str or `LoggingFormat` | `"text"` | Console log format: `"text"` or `"json"`. JSON writes one object per line with an ISO 8601 timestamp (offset included), the account `username`, and the `event` name when present. `emoji`, `colored`, and `date_format` only affect `"text"`; `less` also shortens the messages themselves, so it changes the JSON `message` field too. |
| `console_level` | logging level | `logging.INFO` | Minimum level written to the console. Notifications are not affected; each notifier's `events` list decides what it sends. |
| `console_username` | bool | `False` | Include the account username in console and notification messages. |
| `time_zone` | str or None | `None` | Log time zone, such as `America/Denver`. |
| `date_format` | str | `"dd/mm/yy"` | Date format used in logs and analytics. Use `dd`, `mm`, and `yy` or `yyyy`, separated by `/`, `-`, or `.`. |
| `file_format` | str or `LoggingFormat` | `"text"` | Log file format: `"text"` or `"json"`, with the same fields as the console. `date_format` only affects `"text"`. The dashboard log viewer shows JSON lines as written. |
| `file_level` | logging level | `logging.DEBUG` | Minimum level written to log files. |
| `emoji` | bool | Platform-dependent | Enable emoji; defaults to disabled on Windows and enabled elsewhere. |
| `colored` | bool | `False` | Enable colored console output. |
| `auto_clear` | bool | `True` | Rotate logs daily and retain seven backups. |
| `color_palette` | ColorPalette | Default palette | Customize colors by event. |
| `telegram` | Telegram or None | `None` | Send selected events through Telegram. |
| `discord` | Discord or None | `None` | Send selected events through Discord. |
| `webhook` | Webhook or None | `None` | Send selected events to a generic HTTP endpoint. |
| `matrix` | Matrix or None | `None` | Send selected events to a Matrix room. |
| `pushover` | Pushover or None | `None` | Send selected events through Pushover. |
| `gotify` | Gotify or None | `None` | Send selected events to a Gotify server. |
| `email` | Email or None | `None` | Send selected events through an SMTP server. |
| `ntfy` | Ntfy or None | `None` | Publish selected events to an ntfy topic. |
| `apprise` | Apprise or None | `None` | Send selected events to any service Apprise supports. |
| `daily_report` | bool | `False` | Generate a daily channel-points and Drop activity report. |
| `daily_report_time` | str | `"00:00"` | Local delivery time for the daily report, in 24-hour `HH:MM` format. |

### Color Palette
`ColorPalette` customizes console colors by event name. Unspecified events use
`Fore.RESET`, while prediction wins and losses default to green and red. The
*Watching for points* status line has its own `WATCH_STATUS` key, which
defaults to green; it is a console and file log event only and is never sent
to notifiers. The palette applies only with `colored=True`; with
`colored=False` the *Watching for points* line is still green on the console,
as in earlier releases. Values
may be Colorama constants or case-insensitive color names: `BLACK`, `RED`,
`GREEN`, `YELLOW`, `BLUE`, `MAGENTA`, `CYAN`, `WHITE`, or `RESET`.
```python
from colorama import Fore
ColorPalette(
    STREAMER_ONLINE = Fore.GREEN,
    STREAMER_OFFLINE = Fore.RED,
    GAIN_FOR_RAID = Fore.YELLOW,
    GAIN_FOR_CLAIM = Fore.YELLOW,
    GAIN_FOR_WATCH = Fore.YELLOW,
    GAIN_FOR_WATCH_STREAK = Fore.YELLOW,
    BET_WIN = Fore.GREEN,
    BET_LOSE = Fore.RED,
    BET_REFUND = Fore.RESET,
    BET_FILTERS = Fore.MAGENTA,
    BET_GENERAL = Fore.BLUE,
    BET_FAILED = Fore.RED,
)
```

## Events

Import `Events` from `TwitchChannelPointsMiner.classes.Settings` and select any
of these values in each provider's `events` list.

| Event | Sent when |
|---|---|
| `UPDATE_AVAILABLE` | The update checker finds a newer release. This alert is forced through every configured provider when update checking is enabled. |
| `DAILY_REPORT` | The scheduled point and Drop activity summary is generated. Requires `daily_report=True`. |
| `STREAMER_ONLINE` | A tracked streamer goes live. |
| `STREAMER_OFFLINE` | A tracked streamer goes offline. |
| `GAIN_FOR_RAID` | Channel points are earned for joining a raid. |
| `GAIN_FOR_CLAIM` | Channel points are earned from a claimed bonus. |
| `GAIN_FOR_WATCH` | Channel points are earned for watch time. |
| `GAIN_FOR_WATCH_STREAK` | Channel points are earned from a watch-streak reward. |
| `WATCH_STREAK_FAILED` | The miner gave up on a pending watch streak without Twitch confirming it. It is reported once per broadcast within a run: after the final milestone checks for a `streak_only` window, or after time spent pending reaches `watch_streak_max_minutes` (in the last round when `watch_streak_retry_rounds` is above `1`; a broadcast that gets a new series of rounds after 24 hours can be reported again). See [Watch streaks](watch-streak.md#missed-streaks). |
| `BET_WIN` | A prediction wins and its result is credited. |
| `BET_LOSE` | A prediction loses. |
| `BET_REFUND` | A prediction is canceled or refunded. |
| `BET_FILTERS` | A prediction is skipped because a configured filter does not match. |
| `BET_GENERAL` | General prediction decisions or status messages are produced. |
| `BET_FAILED` | A prediction cannot be placed. |
| `BET_START` | A prediction window opens. |
| `BONUS_CLAIM` | The periodic channel-points bonus is claimed. |
| `MOMENT_CLAIM` | A Twitch Moment is claimed. |
| `JOIN_RAID` | The miner follows a raid to another channel. |
| `DROP_CLAIM` | A completed Drop reward is claimed. A freshly claimed reward that is a code adds that the code is ready to redeem in the Twitch Drops inventory, with its link; the quest "Reward earned" lines for rewards Twitch grants by itself don't. |
| `DROP_STATUS` | Drop discovery, eligibility, or progress status is reported. This can be verbose. |
| `DROP_LINK_REQUIRED` | A finished Drop can't be claimed because the campaign's game account isn't linked to Twitch. Sent once per campaign per run (so again after a restart) with the link URL, and once more when its Drops have been claimed. |
| `DROPS_EXHAUSTED` | At the last campaign refresh, nothing was left for the miner to watch for: no running Drops campaign or open quest (a stored quest the dashboard doesn't list counts) has a drop in its dates that is unclaimed, short of its minutes and not waiting for a subscription. A finished drop waiting for its claim or a game account link doesn't count, nor does a campaign the account has completed, a quest drop on a lane not selected on Twitch, or a badge reward the Drop badge catalog takes out (a badge the account owns, or one not earned by watching), stored quests included. Read only from a complete refresh (every campaign's details answered and the inventory read), so a failed request doesn't send it. Sent once per run (a restart resets it, a config reload doesn't), and again only after a complete refresh has seen something to earn. Campaigns count whether or not a tracked channel streams their game. |
| `CHAT_MENTION` | The configured username is mentioned in joined chat. Chat presence must be enabled. |
| `GIFTED_SUB` | Someone gifts this account a sub in a joined chat. Chat presence must be enabled. Anonymous gifts are reported as "An Anonymous Gifter". |
| `CONFIGURATION` | Startup, reload, authentication, or other configuration information requires attention. Critical authentication alerts may be forced through configured providers. |
| `WATCH_NOT_CREDITED` | Twitch accepted 15 minutes of a channel's minute-watched events on one broadcast without paying any `WATCH` or `WATCH_STREAK` points. Sent once per channel per broadcast. See [When Twitch stops crediting watch time](watch-streak.md#when-twitch-stops-crediting-watch-time). |
| `WATCH_STATUS` | Never sent. It only names the *Watching for points* status line for `ColorPalette`; adding it to a notifier's `events` has no effect. |

## StreamerSettings

| Key | Type | Default | Description |
|---|---|---|---|
| `make_predictions` | bool | `True` | Participate in channel-point predictions. |
| `follow_raid` | bool | `True` | Follow eligible raids. |
| `claim_drops` | bool | `True` | Accumulate Drop watch progress and claim available Drops. |
| `claim_moments` | bool | `True` | Claim available [Moments](https://help.twitch.tv/s/article/moments). |
| `watch_streak` | bool | `True` | Prioritize available watch-streak rewards. |
| `streak_only` | bool or int | `False` | Watch the channel only for its watch streak: at most ~10 minutes per broadcast (or the integer number of minutes given), then leave it until the streak is claimed. See [Watch streaks](watch-streak.md). |
| `favorite` | bool | `False` | Prioritize this streamer when `Priority.FAVORITE` is configured. |
| `points_limit` | int or None | `None` | Stop watching at this balance, except for an eligible pending watch streak. |
| `community_goals` | bool | `False` | Contribute the maximum allowed points to community goals. |
| `bet` | BetSettings | Default settings | Configure prediction strategy, limits, filters, and timing. |
| `chat` | ChatPresence | `ONLINE` | Control when the miner joins IRC chat. |
| `gift_sub_thanks` | bool | `False` | Send a thank-you message in chat when someone gifts this account a sub there. Requires chat presence. |
| `gift_sub_message` | str | `"Thanks for the sub!"` | Thank-you text. Optionally add placeholders `{gifter}`, `{channel}` or `{tier}`, for example `"Thanks for the {tier} sub, {gifter}!"`. |

Allowed values for `chat` are:
- `ALWAYS` Join in IRC chat and never leave
- `NEVER` Never join IRC chat
- `ONLINE` Participate in IRC chat while the streamer is online (leave when offline)
- `OFFLINE` Participate in IRC chat while the streamer is offline (leave when online)

The miner connects to Twitch IRC over TLS on port 6697. If the TLS handshake fails, it doesn't join that chat yet: it retries TLS after 30 seconds, doubling the wait up to 15 minutes, and joins as soon as a handshake succeeds. It never falls back to plaintext port 6667 on its own, because that sends your chat OAuth token unencrypted. On a network that blocks port 6697, set the environment variable `TCPM_ALLOW_PLAINTEXT_IRC=1` to allow plaintext IRC. Connecting to a chat, including the TLS handshake, times out after 15 seconds and is retried later. Leaving a chat or stopping the miner interrupts a connection that is still being set up.

Gifted subs are only seen in chats the miner has joined, so `chat` must not be `NEVER` and the gift must arrive while the miner is in that chat. Check the channel's chat rules before turning on `gift_sub_thanks`: emote-only, followers-only or subscriber-only modes and bot rules can block or ban automated messages.

The log shows "Join IRC Chat" once Twitch has accepted the chat login and the join. If Twitch refuses the chat login, the miner logs a warning for that chat and keeps retrying in the background; mentions and gifted subs from that chat aren't seen until a login is accepted.
