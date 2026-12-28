# Analytics

[Back to the README](../README.md)

The optional analytics server provides a browser-based view of channel-point
history, Drops, and miner logs. The points chart includes tooltips with the
balance, timestamp, and gain or spend reason. Annotations highlight predictions,
watch streaks, and other significant changes, and can be disabled in the page.
The interface also includes light and dark themes.

The **Config** tab manages explicit streamers, categories and their order,
per-streamer behavior, category discovery, stream sources, logging, daily
reports, History settings, and notification providers. Streamer additions/removals and category
list changes are detected by the running miner; controls marked in the page as
restart-required take effect on the next start, or immediately through the
**Restart now** button at the bottom of the Config tab (the in-process
restart the dashboard already uses for reauthentication). Save each section
you edited before restarting. If you still have unsaved edits, cancel the
restart to keep them on the page.

Each streamer in the **Configured streamers** list has a **Configure** button.
It opens a dialog with every `StreamerSettings` option, the prediction
(`BetSettings`) options and the bet filter included; see
[Streamer settings](settings.md#streamersettings) and
[Predictions](predictions.md). The dialog shows the settings the miner runs
the streamer with: what its entry in `config.py` sets, and the rest inherited
from `streamer_settings` in `MINER_CONFIG`. **Save** writes only the settings
you changed into that entry, so the others stay inherited. The dialog stays
open until you save or click **Close**: a click outside it or Escape doesn't
close it, and **Close** asks before discarding unsaved changes. A save that
is refused keeps the dialog open with the reason. Restart the miner to apply
saved streamer settings. **No limit** removes a streamer's points limit (an empty
limit box isn't saved). A streamer can't turn off a bet filter or remove a points
limit that `streamer_settings` sets for every streamer, because a streamer's
`filter_condition=None` or `points_limit=None` inherits it; change or remove
that global setting in `config.py` instead.

The prediction settings show which values the streamer takes from
`streamer_settings`: an empty box whose hint gives the global value, or a
list on its **Global default** choice. Emptying a box or choosing **Global
default** removes the streamer's own value from its `BetSettings(...)` in
`config.py` (one passed positionally becomes `None`), so it follows the global
setting again. A value you type or choose for an inherited field is saved as
the streamer's own, even when it equals the global one, so a later change of
the global setting no longer changes it. The bet filter works as described
above. A delay or delay mode
handed back this way is checked against the other one; when the global value
can't be read, choose a value for the streamer instead.

While a username is listed more than once in `STREAMERS`, no streamer can be
configured from the dashboard: every **Configure** button is disabled and
names that username, because the miner uses only one of those entries and the
dashboard refuses every streamer's save until the list is fixed. Remove the
extra entry in `config.py`.

A setting `config.py` gives through a variable or another expression the
dashboard can't read, or as a value of another type (say
`points_limit="1000"`), shows as unknown: an indeterminate checkbox, an empty
box, or an **Unknown** choice. It is saved only once you fill it in. A value
in the streamer's own entry that isn't a plain literal (a variable or
another expression) is also shown disabled, because the dashboard can't
change it without losing what `config.py` says; edit it in `config.py`. A
literal of another type can be replaced. When `config.py` uses `STREAMERS` again after setting
it (for example `STREAMERS[0].settings.favorite = True`, or a loop over it),
the dialog can't tell what the miner ends up with, so it shows every setting
as unknown and read-only.

Dashboard changes are written directly to their canonical `STREAMERS`,
`MINER_CONFIG`, `MINE_CONFIG`, and `ANALYTICS_CONFIG` values in `config.py`; unrelated source and
comments are preserved. An existing `web-config.json` is imported automatically
and renamed to `.web-config.json.migrated.bak`. Notification
credentials are write-only in the browser: existing values are reported only
as configured, never returned by the API, and blank credential fields retain
the saved value. Protect the Config tab with the same analytics authentication
and HTTPS guidance described below.

| Light theme | Dark theme |
| ----------- | ---------- |
| ![Light theme](../assets/chart-analytics-light.png) | ![Dark theme](../assets/chart-analytics-dark.png) |

Enable storage with `MINER_CONFIG["enable_analytics"] = True` and configure the
server through `ANALYTICS_CONFIG`. The chart refreshes every `refresh` minutes.
`port` defaults to `54455` for a newly created `ANALYTICS_CONFIG` (chosen to
avoid the common conflicts on port `5000`); an existing configuration that
already sets `port` keeps that value untouched.
The log viewer polls every `log_poll_interval` seconds (default `5`; accepted
range `1` to `180`), and `days_ago` controls the chart's initial time range.

For access from another machine, bind to `0.0.0.0` and provide a strong
`password`; remote binds without a password are rejected unless
`trust_proxy_auth=True` is set. Sign in with the configured Twitch username and
analytics password. The built-in server uses plain HTTP, so expose it only on a
trusted network or behind an HTTPS reverse proxy. Background and design context
are available in [issue #96](https://github.com/Tkd-Alex/Twitch-Channel-Points-Miner-v2/issues/96).

If Traefik and Authelia are the only way to reach the dashboard, see
[Traefik + Authelia](traefik-authelia.md).
```python
MINER_CONFIG = {
    "username": "your-twitch-username",
    "enable_analytics": True,
}

ANALYTICS_CONFIG = {
    "host": "127.0.0.1",
    "port": 54455,
    "refresh": 5,
    "days_ago": 7,
    "log_poll_interval": 5,
    "history_retention_days": 730,
    "history_import_analytics": True,
}
```

Each streamer's points chart is stored in `analytics/<username>/<streamer>.json`.
A channel whose name the miner already uses for a file there (`now_watching`,
`drops_by_category` or `dashboard_prefs`) gets `<streamer>.channel.json` instead;
the dashboard still shows it under its own name.

The optional durable session, watch-time, streak, drop and per-game history is
stored in `analytics/<username>/history/` and
`analytics/<username>/history.sqlite3`. See
[History](history.md#history) for how it is recorded, storage, retention,
Docker volume and SQLite network-share guidance.

## Analytics security and HTTPS reverse proxy

The analytics server contains account activity and miner logs. Its built-in authentication uses HTTP Basic authentication, which does not encrypt credentials or response data. Binding it to `0.0.0.0` exposes it to every reachable network interface; use a strong, unique analytics password and do not expose the analytics port (`54455` by default) directly to the internet.

For remote access, keep the miner bound to loopback and terminate HTTPS in a reverse proxy. A minimal nginx location looks like this:

```nginx
server {
    listen 443 ssl;
    server_name analytics.example.com;

    ssl_certificate /etc/letsencrypt/live/analytics.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/analytics.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:54455;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

Set `ANALYTICS_CONFIG={"host": "127.0.0.1", "password": "a-strong-password"}`
behind that proxy. If you disable the built-in password with
`trust_proxy_auth=True`, also set `allowed_hosts` to the proxy's public
hostname so the loopback DNS-rebinding Host guard keeps working. Restrict the
proxy further with a firewall, VPN, or IP allowlist where possible. nginx and
certificate provisioning must be configured for your operating system and
domain; the example only shows the relevant proxy boundary.

## Enabling analytics storage

Disabling analytics reduces memory and disk use because the miner does not create
or update analytics JSON files.

Set `MINER_CONFIG["enable_analytics"]` to `True` when using the analytics server.
Otherwise leave it `False` (the default).
