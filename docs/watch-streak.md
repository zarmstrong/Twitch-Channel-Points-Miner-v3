# Watch streaks

[Back to the README](../README.md)

The miner prioritizes a streamer with a pending watch streak so the streak is
not missed. A pending streak can bypass `points_limit` until Twitch confirms the
streak, for at most `watch_streak_max_minutes` minutes in a watch slot per
broadcast (per round with [retry rounds](#retry-rounds)).

Before treating a streak as pending, the miner checks Twitch's milestone for the
current broadcast. A streak already awarded before startup, or on a first visit,
is therefore not farmed again. The first broadcast of a streak advances the
milestone without paying bonus points, so Twitch sends no `WATCH_STREAK` event
for it. While a streak is pending, the miner rechecks the milestone after about
five watched minutes and then every few minutes, so the channel stops holding a
watch slot once the streak is confirmed.

Watched minutes count only time the channel actually holds a watch slot. Time it
spends waiting for a slot doesn't count.

## Unconfirmed streaks

Some streaks are never confirmed. A channel without channel points has no
streak, and watch time that Twitch doesn't credit never advances one. After
`watch_streak_max_minutes` minutes in a watch slot without a confirmation, the
miner stops prioritizing the streak for the rest of that broadcast (unless
[retry rounds](#retry-rounds) are on). These
minutes include time whose minute-watched events Twitch didn't accept, so a
channel that isn't being credited can't keep its slot either. The channel then
competes for a slot like any other, and `points_limit` applies to it again.

Watched minutes and slot time are counted in memory. If the miner restarts while the same
broadcast is live, the count starts again from zero, and so does a `streak_only`
window.

Set it in `MINE_CONFIG`:

```python
MINE_CONFIG = {
    "watch_streak_max_minutes": 20,
}
```

The default is `20`. Values are kept between `11` and `60`; anything outside
that range is clamped, with a warning in the log. A change applies after a
restart.

### Retry rounds

`watch_streak_retry_rounds` gives an unconfirmed streak that budget more than
once per broadcast:

```python
MINE_CONFIG = {
    "watch_streak_max_minutes": 20,
    "watch_streak_retry_rounds": 3,
}
```

The default, `1`, gives the streak up after the first budget, as described
above. With a higher number:

- Each round lasts `watch_streak_max_minutes` minutes in a watch slot. After a
  round that isn't the last, the streak rests for 30 minutes: it isn't
  prioritized, and `points_limit` applies again. The miner logs the end of the
  round and the start of the next one at INFO, and sends no
  `WATCH_STREAK_FAILED`.
- After the rest, if the channel is online, the streak is pending again with a
  full budget, and a check of Twitch's milestone is queued. A streak confirmed
  or awarded during the rest is not tried again.
- After the last round the miner gives the streak up and reports it as
  [missed](#missed-streaks).
- If the same broadcast is still live 24 hours after the first round began, and
  the streak was given up without being confirmed since, a new series starts at
  round 1. If the last round ends later than that, the new series starts at once.
- A new broadcast starts over at round 1. Going offline and back online on the
  same broadcast keeps the round and the rest.

Use a whole number from `1` to `10`; any other value is logged as an error and
`1` is used. A change applies after a restart. The rounds are kept in memory
only, so a miner restart begins a new series for a broadcast that is still live.

Rounds don't change the [`streak_only`](#streak_only) window. Once it closes,
its final milestone checks decide the streak, and giving it up there is final:
no further round and no new series. The minutes already watched are kept across
rounds, so a later round doesn't watch a channel past its window again; it only
runs those final checks.

## Missed streaks

When the miner stops trying to earn a pending streak, it logs a warning that it
failed to earn that broadcast's streak. This happens in two cases:

- a `streak_only` channel's window closed and all of its final milestone checks
  answered without confirming the streak;
- an unconfirmed streak reached `watch_streak_max_minutes` in a watch slot, in
  the last round when `watch_streak_retry_rounds` is above `1`.

For a `streak_only` channel the failure is decided from Twitch's milestone
answers, not from a missing `WATCH_STREAK` points message. The first broadcast
of a streak advances the milestone without paying a bonus, so it sends no such
message; a milestone that advanced still counts as confirmed there. The
`watch_streak_max_minutes` case is decided from the time spent pending, without
waiting for another milestone answer. A late `WATCH_STREAK` points award that
arrives after the warning is still credited by the normal points handling;
periodic polling of that streak's milestone stops. A reconnect to the same
broadcast can still trigger one lookup.

The warning carries the `WATCH_STREAK_FAILED` event. Add it to a notifier's
`events` list to receive the notification; for example:

```python
telegram=Telegram(
    ...
    events=[Events.WATCH_STREAK_FAILED],
)
```

The miner logs it once per broadcast within one run, or once per series of
[retry rounds](#retry-rounds) on a broadcast that gets another one after 24
hours. If the miner restarts
while the same broadcast is still live, the in-memory state starts over and
the same broadcast can be reported again. A broadcast that ends before either
case is reached is not reported as missed. If its last `streak_only` final
check was answered before it ended, the warning has already been logged.

## Logical streams

Twitch counts a broadcast that starts less than 30 minutes after the previous
one ended as the same stream for watch-streak purposes. A claim made on any
broadcast in that chain covers the current broadcast, so the miner does not farm
it again.

The miner measures that gap itself, from the last time it saw the previous
broadcast live to the start time Twitch reports for the new one. It may notice
a broadcast end late, for example when a reconnect drops Twitch's offline
message or the machine was asleep, so it never measures from that moment. The
measured gap is therefore never shorter than the real one. Either end can come
from this machine's clock, and the clock can be corrected between the two, so
only a gap under 26 minutes counts as a continuation: with the host clock within
2 minutes of the real time (as NTP keeps it), a claim is never carried into a
broadcast that really started 30 or more minutes later. A
continuation the miner can't prove is watched again, for at most
`watch_streak_max_minutes` (per [retry round](#retry-rounds)), rather than
risking a broken streak.

The gap is defined by `WATCH_STREAK_STREAM_GAP_SECONDS` (30 minutes) and the
clock margin by `WATCH_STREAK_CLOCK_SKEW_SECONDS` (2 minutes) in
`TwitchChannelPointsMiner/constants.py`.

## `streak_only`

Set `streak_only` in `StreamerSettings` to watch a channel only for its watch
streak:

```python
STREAMERS = [
    Streamer(
        "some-channel",
        settings=StreamerSettings(streak_only=True),
    ),
]
```

With `streak_only=True`, each broadcast is watched for at most about 10 minutes,
and never longer than `watch_streak_max_minutes` (per
[retry round](#retry-rounds)).
The channel is left once the streak is claimed, so no extra watch-time points
are farmed there. A counted broadcast needs only a few minutes, so
multi-broadcast streaks advance without camping the whole stream.

Set an integer to override the per-broadcast window in minutes:

```python
StreamerSettings(streak_only=5)
```

In the Config tab's **Configure** dialog for a streamer, the window shows in
**Streak window (minutes)** under a ticked **Streak only** box. Saving other
settings there keeps it. Emptying the box sets `streak_only=True` (the default
window), and unticking **Streak only** turns the option off.

`streak_only` defaults to `False`.

## When Twitch stops crediting watch time

Twitch accepts a minute-watched event with status 204 even when it credits
nothing for it, so a successful post alone doesn't prove that watch time
counts. The miner therefore also counts, per channel and broadcast, how long
its accepted events have gone without a `WATCH` or `WATCH_STREAK` points
payout. Twitch pays `WATCH` points about every 5 minutes. Time out of a watch
slot doesn't count (the time from the last accepted event until the slot
was lost does), and neither does more than one minute between two accepted
events.

After 15 minutes without a payout (about three missed payouts, so a
channel capped by `watch_streak_max_minutes` is still checked) it logs a
warning such as this example with `"spade"` selected:

```
some-channel: 15 minutes of accepted minute-watched posts (spade) but no WATCH points from Twitch. Twitch may have stopped crediting this path; try watch_event_transport="gql"
```

The warning is sent once per channel per broadcast, with the
`WATCH_NOT_CREDITED` event, so a notifier can be set up for it. When it fires
for every watched channel, set `MINE_CONFIG["watch_event_transport"]` to the
other value it names (see
[Watch event transport](settings.md#watch-event-transport)) and restart. When
it fires for one channel only, that channel may have channel points turned off,
or the PubSub connection may have missed the payout.
