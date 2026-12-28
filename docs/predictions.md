# Predictions

[Back to the README](../README.md)

On the **Config** tab, find the channel under **Configured streamers** and
click **Configure**. Under **Predictions**, check **Make predictions** to
participate or clear it to skip predictions for this channel. Save the
streamer settings and restart the miner for changes to take effect.

In `config.py`, the switch is `make_predictions` in `StreamerSettings`. The
options below go inside `bet=BetSettings(...)`. A streamer inherits any
options you leave out from the [global settings](analytics.md).
The table lists the built-in defaults. The [example config](../config.example.py)
sets its own minimum balance, stealth mode and filter.

## BetSettings

| Key | Type | Default | Description |
|---|---|---|---|
| `strategy` | Strategy | `SMART` | Prediction outcome-selection strategy. |
| `percentage` | int | `5` | Percentage of the current balance to place. |
| `percentage_gap` | int | `20` | Percentage-point gap used by the SMART strategy. |
| `max_points` | int | `50000` | Maximum calculated prediction amount. |
| `minimum_points` | int | `0` | Balance that must be exceeded before placing a prediction. |
| `stealth_mode` | bool | `False` | Keep a large prediction just below the current highest prediction. |
| `filter_condition` | FilterCondition or None | `None` | Optional condition that must pass before placing a prediction. |
| `delay_mode` | DelayMode | `FROM_END` | How prediction timing is calculated. |
| `delay` | float | `6` | Timing value interpreted according to `delay_mode`. |

### Bet strategy

The strategy chooses an outcome. **Percentage of balance** (`percentage`)
controls how many points to put on it, whichever strategy you use.

Suppose 100 people have placed 10,000 points across three outcomes:

| Outcome | People | Total points | Largest single prediction | Odds |
|---|---:|---:|---:|---:|
| A | 45 | 3,000 | 800 | 3.33 |
| B | 35 | 5,000 | 500 | 2.00 |
| C | 20 | 2,000 | 1,500 | 5.00 |

| Strategy | What it compares | Pick in this example |
|---|---|---|
| `MOST_VOTED` | Number of people on each outcome | **A** has 45 people. |
| `PERCENTAGE` | Highest odds percentage (approximately the share of all points) | **B** has 50% of the points. |
| `SMART_MONEY` | Largest single prediction on each outcome | **C** has one prediction of 1,500 points. |
| `HIGH_ODDS` | Highest odds (total points divided by points on that outcome) | **C** has odds of 5.00. |
| `SMART` | Lead in share of users between the two most popular outcomes | **C** with the default gap of 20. See below. |
| `NUMBER_1` through `NUMBER_8` | Position in the list, counting from 1 | `NUMBER_2` picks **B**. A missing position such as `NUMBER_4` falls back to the first outcome (**A**). |

**How SMART uses the gap.** A leads B by 45% − 35% = 10 percentage points.
With `percentage_gap=20`, the lead is too small, so the miner looks for the
highest odds **across all outcomes**, including C. With `percentage_gap=10`,
the lead meets the threshold exactly, so it picks A. The leader can have
fewer than half the votes.

![Two-outcome prediction](../assets/prediction.png)

In the screenshot, 21 of 30 people chose “over 7.5” but 56% of the points
went to “under 7.5”. `MOST_VOTED` picks “over” and `PERCENTAGE` picks “under”.
`SMART` picks “over” at the default gap because 70% − 30% = 40 percentage points.
In a two-outcome prediction like this one, `NUMBER_1` is the blue side and
`NUMBER_2` the pink side.

### How many points?

With a balance of 10,000, `percentage=5` gives 500 points. Setting
`max_points=300` caps that at 300. If `stealth_mode` is on and the chosen
outcome's largest prediction is 250, the miner reduces the amount to just
below 250. It skips amounts below 10 points.

`minimum_points` checks the balance when scheduling a prediction.
With `minimum_points=20000`, a balance of exactly 20,000 is too low.
The miner can spend below that balance once the check passes.

### FilterCondition

| Key | Type | Default | Description |
|---|---|---|---|
| `by` | OutcomeKeys | `None` | Prediction value to evaluate. |
| `where` | Condition | `None` | Comparison operator. |
| `value` | number | `None` | Comparison target. |

The miner picks an outcome first. If the filter fails, it skips the whole
prediction. It never tries the next outcome.

| Scope | `by` | What the filter compares |
|---|---|---|
| All outcomes | `TOTAL_USERS`, `TOTAL_POINTS` | Total participants or points across the prediction. |
| Selected outcome | `DECISION_USERS`, `DECISION_POINTS` | Participants or points on that outcome. |
| Selected outcome | `PERCENTAGE_USERS`, `ODDS_PERCENTAGE` | Share of users or odds percentage, on a 0–100 scale. |
| Selected outcome | `ODDS`, `TOP_POINTS` | Odds or the largest individual prediction on that outcome. |

Use `GT` (greater than), `LT` (less than), `GTE` (at least) or `LTE` (at most)
for `where`.

#### Example

Require more than 200 total participants:

```python
FilterCondition(by=OutcomeKeys.TOTAL_USERS, where=Condition.GT, value=200)
```

Require the selected outcome's odds to be at least 1.3:

```python
FilterCondition(by=OutcomeKeys.ODDS, where=Condition.GTE, value=1.3)
```

Require the largest prediction on the selected outcome to be below 2,000 points:

```python
FilterCondition(by=OutcomeKeys.TOP_POINTS, where=Condition.LT, value=2000)
```

### DelayMode

For a 10-minute prediction window, these are the target times:

| Delay mode | What to enter | Time after opening |
|---|---|---|
| `FROM_START` | `delay=20` seconds after opening | 20 seconds |
| `FROM_END` | `delay=20` seconds before closing | 9 minutes 40 seconds |
| `PERCENTAGE` | `delay=0.2` for 20% of the window | 2 minutes |

Use a fraction from 0 to 1 for `DelayMode.PERCENTAGE`. The balance setting
uses whole percentages instead, so 5% of your balance is `percentage=5`.

With `FROM_START`, a `delay` longer than the window targets the moment the
window closes. With `FROM_END`, a `delay` longer than the window targets the
moment the prediction opened.

The miner schedules the bet when Twitch's message that the prediction has
opened reaches it. It goes by the time stamped on that message, or by its own
clock if the message has none. If the target time is not later than that, the
miner doesn't schedule a bet and skips the prediction.

## Results of bets placed by hand

The miner still bets when its timer fires even if you've already bet on that prediction in the browser. Twitch accepts the miner's bet only when it's on the outcome you picked, and then adds it to yours. The result line, the prediction annotations on the Points tab and the session report use the bet Twitch reports: its outcome and the points on it.

- The points come from the totals Twitch reports. If those don't say how many points are on the bet, for example because points were added without a new total, the result shows the amount as unknown and leaves that prediction out of the session report. When neither the bet nor the payout is known, the points Twitch credited for the result are not counted as a gain or a refund either. The miner finds that credit by the time Twitch sent it, which is when it sent the result; a credit without a send time stays counted.
- A result uses the total Twitch sends with it. Without one, the amount is also unknown when Twitch's earlier reports can't be put in order, arrived while the miner's own bet was being placed or after Twitch accepted it, or when the miner's bet failed without an answer from Twitch. Twitch can deliver a report late, so one that arrives after the miner's bet may or may not include it.
