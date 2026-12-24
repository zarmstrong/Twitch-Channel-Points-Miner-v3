import errno
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from threading import Lock, Thread, Timer
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from flask import Flask, Response, cli, g, render_template, request

from TwitchChannelPointsMiner import __version__, config_requests
from TwitchChannelPointsMiner.analytics_files import chart_file_name, chart_username
from TwitchChannelPointsMiner.classes.NotificationError import SendResult
from TwitchChannelPointsMiner.classes.Settings import (
    ANALYTICS_FILE_MUTEX,
    DROPS_FILE_MUTEX,
    NOW_WATCHING_FILE_MUTEX,
    Settings,
)
from TwitchChannelPointsMiner.config_editor import (
    CONFIG_FILE_MUTEX,
    NOTIFICATION_SCHEMAS,
    ConfigEditError,
    read_managed_web_config,
    update_managed_web_config,
)
from TwitchChannelPointsMiner.constants import GITHUB_REPOSITORY_URL
from TwitchChannelPointsMiner.durable_files import (
    UNREADABLE_ERRORS,
    flush_to_disk,
    require_shape,
)

cli.show_server_banner = lambda *_: None
logger = logging.getLogger(__name__)

MAX_LOG_TAIL_BYTES = 1024 * 1024
UPDATE_DISMISSAL_COOKIE = "tcpm_update_dismissed_version"
RESPONSE_CACHE_TTL_SECONDS = 10.0
# Grace for the restart response to flush to the client before the restart
# event wakes the main loop: the restart execs the process once it lands, and
# a connection reset on the request that triggered it would look like a failure.
RESTART_REQUEST_DELAY_SECONDS = 0.5
# Response header naming this server process. It changes when the miner
# restarts, which is how the dashboard tells the new process from the old one.
MINER_INSTANCE_HEADER = "X-Miner-Instance"

# Extensions the static-file route serves without authentication (see
# require_authentication() below) - the assets folder this route reads from
# also holds full page templates, which must not be exempted the same way.
_STATIC_BYPASS_EXTENSIONS = {
    ".css",
    ".js",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
}

# Set by windows_launcher.py, which runs the AnalyticsServer thread inside
# the same process as its own trusted desktop shell - never by Docker or a
# plain source checkout. Lets the shell's own embedded dashboard skip the
# Basic Auth prompt without weakening it for anyone else: a browser opened
# by anything other than that same process's launcher never has this token.
SHELL_BYPASS_TOKEN_ENV_VAR = "TCPM_SHELL_ANALYTICS_TOKEN"
SHELL_BYPASS_COOKIE = "tcpm_shell_token"

# Set by windows_launcher.py from its bundled commit_hash.txt (see
# build_windows.bat) before starting the miner thread - unset (and the
# footer line below just omitted) for Docker or a plain source checkout,
# which have no such build-time artifact to read.
BUILD_COMMIT_ENV_VAR = "TCPM_BUILD_COMMIT"

# charts.html's own display preferences (dark mode, annotations, header
# visibility, ...) - normally just localStorage on the browser making the
# request, which works fine for a real browser tab or the Docker deployment.
# The Windows desktop shell embeds this same page in an iframe on a
# different origin than its own synthetic top-level page though, and that
# cross-origin embedding is exactly the case browsers restrict localStorage
# in - so charts.html's safeStorage falls back to these server-persisted
# copies there instead of losing them on every reload. An explicit allowlist
# (not "whatever key/value the page sends") keeps this file from becoming an
# arbitrary write target for anything that can reach this endpoint.
DASHBOARD_PREFS_FILENAME = "dashboard_prefs.json"
ALLOWED_DASHBOARD_PREF_KEYS = {
    "dark-mode",
    "annotations",
    "headerVisibility",
    "dropsFilter",
    "sort-by",
    "dashboardTab",
    "selectedStreamer",
    "selectedDropCategory",
}
MAX_DASHBOARD_PREF_VALUE_LENGTH = 256
# Held while dashboard_prefs.json is open, by its readers and by the save
# that rewrites it in place, so a page render never reads a half-written
# file. Its own lock rather than ANALYTICS_FILE_MUTEX, so a page render
# never waits for a streamer's analytics write.
DASHBOARD_PREFS_LOCK = Lock()

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ADDRESS_IN_USE_ERRNOS = frozenset(
    code
    for code in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None))
    if code is not None
)


class TTLResponseCache:
    """Thread-safe TTL cache for expensive dashboard JSON responses.

    The analytics dashboard polls /streamers and /json_all every few seconds;
    both re-read and re-parse every (ever-growing) streamer analytics file on
    each request. Behind a reverse proxy that burst of work competes with the
    miner's own threads and can stall responses until the proxy times out.
    Serving a cached response for a short window keeps polling cheap without
    any user-visible staleness beyond a few seconds.
    """

    def __init__(self, ttl_seconds=RESPONSE_CACHE_TTL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self._entries = {}
        self._mutex = Lock()

    def get(self, key):
        if self.ttl_seconds <= 0:
            return None
        with self._mutex:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, payload = entry
            if expires_at <= time.monotonic():
                self._entries.pop(key, None)
                return None
            return payload

    def set(self, key, payload):
        if self.ttl_seconds <= 0:
            return
        with self._mutex:
            # Callers that vary their key per-request (e.g. keying on a
            # file's mtime so a change is visible immediately instead of
            # waiting out the TTL) would otherwise accumulate one entry per
            # write forever, since an expired key is only ever swept when
            # that exact key is re-fetched. Sweep expired entries here too
            # so such callers stay bounded.
            now = time.monotonic()
            expired = [
                existing_key
                for existing_key, (expires_at, _payload) in self._entries.items()
                if expires_at <= now
            ]
            for existing_key in expired:
                self._entries.pop(existing_key, None)

            self._entries[key] = (now + self.ttl_seconds, payload)

    def clear(self):
        with self._mutex:
            self._entries.clear()


def _secret_matches(supplied, expected):
    """Constant-time comparison that also accepts non-ASCII text.

    secrets.compare_digest raises TypeError for str arguments containing
    non-ASCII characters, which would turn a password such as "pässword" (or
    any request carrying one) into an HTTP 500 instead of a login check.
    """
    return secrets.compare_digest(
        str(supplied).encode("utf-8"), str(expected).encode("utf-8")
    )


_IPV4_NUMBERS_RE = re.compile(r"(0x[0-9a-f]*|\d+)(\.(0x[0-9a-f]*|\d+)){0,3}\.?")
_HOSTNAME_RE = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?\.?")


def _parse_ipv4_numbers(hostname):
    """Dotted IPv4 text for "192.168.257", "0300.0250.1.1" or "0x", else None.

    The WHATWG URL rules browsers use: one to four numbers, each decimal,
    0-prefixed octal or 0x hexadecimal ("0x" alone is 0), with the last number
    filling the remaining bytes, and one trailing dot dropped.
    """
    parts = hostname.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    if len(parts) > 4:
        return None
    numbers = []
    for part in parts:
        try:
            if part[:2] in ("0x", "0X"):
                numbers.append(int(part[2:] or "0", 16))
            elif len(part) > 1 and part[0] == "0":
                numbers.append(int(part, 8))
            else:
                numbers.append(int(part, 10))
        except ValueError:
            return None
    if any(number > 255 for number in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1]
    for position, number in enumerate(numbers[:-1]):
        value += number << (8 * (3 - position))
    return str(ipaddress.IPv4Address(value))


def _canonical_hostname(hostname):
    """Lowercase host in one spelling: IP addresses compressed, names as IDNA.

    Applied to both the configured entries and the request's Host header, so
    "2001:db8:0:0:0:0:0:1" matches "[2001:db8::1]" and "münchen.example.com"
    matches the "xn--mnchen-3ya.example.com" that HTTP clients send.
    """
    hostname = (hostname or "").lower()
    if not hostname:
        return ""
    if not hostname.isascii():
        try:
            import idna

            # UTS 46 mapping and Punycode as browsers do it (non-transitional,
            # so "ß" stays), not the stdlib "idna" codec, which folds it
            # into "ss" and would allow a different domain.
            hostname = idna.encode(hostname, uts46=True, transitional=False).decode(
                "ascii"
            )
        except (ImportError, UnicodeError):
            # idna.IDNAError is a UnicodeError. Without the package (requests
            # depends on it, so it is normally there) or for a name it
            # refuses, give up: an approximate mapping could admit a
            # different domain than the one configured.
            return ""
    try:
        return str(ipaddress.ip_address(hostname))
    except ValueError:
        pass
    if _IPV4_NUMBERS_RE.fullmatch(hostname):
        # Browsers read "192.168.257" or "0300.0250.1.1" as an IPv4 address.
        return _parse_ipv4_numbers(hostname) or hostname
    return hostname


def _request_hostname(host_header):
    """Hostname from a Host header, lowercased, without port or IPv6 brackets."""
    try:
        return _canonical_hostname(urlsplit(f"//{host_header}").hostname)
    except ValueError:
        return ""


def _allowed_hostname(entry):
    """Host name for one ANALYTICS_CONFIG["allowed_hosts"] entry, or "".

    Accepts what users paste besides a bare name: a port, a full URL such as
    "https://miner.example.com/", and a bare IPv6 address.
    """
    entry = str(entry).strip()
    if "://" in entry:
        if "\\" in re.split(r"[/?#]", entry.split("://", 1)[1], maxsplit=1)[0]:
            # Browsers read a backslash as a slash, urlsplit does not, so the
            # two would disagree about which host the URL names.
            return ""
        try:
            # Clients percent-decode the host of a URL.
            hostname = _canonical_hostname(
                unquote(urlsplit(entry).hostname or "", errors="strict")
            )
        except ValueError:
            return ""
    else:
        try:
            # A bare IPv6 address has colons that urlsplit would take for a port.
            return str(ipaddress.ip_address(entry))
        except ValueError:
            hostname = _request_hostname(entry)
    # Anything else is no host name: spaces, "%", "@" and the like.
    if _HOSTNAME_RE.fullmatch(hostname):
        return hostname
    try:
        return str(ipaddress.ip_address(hostname))
    except ValueError:
        return ""


def _is_cross_site_request():
    # Browsers attach cached Basic credentials to cross-site form POSTs, e.g.
    # to /config/notifications/<provider>/test, which takes no body - so a
    # page on another site could trigger state changes. Reject mutating
    # requests whose Origin (or, lacking one, Sec-Fetch-Site) says they came
    # from another site. Requests with neither header (curl, scripts) pass.
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    origin = request.headers.get("Origin")
    if origin is not None:
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:
            return True
        # A reverse proxy that rewrites Host (nginx does by default) usually
        # passes the browser's host in X-Forwarded-Host. A cross-site form
        # can't set that header, so matching it is still same-site.
        allowed = {request.host.lower()}
        forwarded_host = request.headers.get("X-Forwarded-Host")
        if forwarded_host:
            allowed.add(forwarded_host.split(",")[0].strip().lower())
        return origin_host not in allowed
    return request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number_or_zero(value):
    return value if _is_number(value) else 0


def bounded_log_start(file_size, last_received_index, tail_bytes=None):
    """Return a safe absolute offset for an analytics log response.

    Older cached dashboard clients may omit ``tailBytes`` and repeatedly ask for
    the log from byte zero.  Never let one request read an unbounded log into
    memory and monopolize the miner process.
    """
    position = last_received_index if last_received_index <= file_size else 0
    response_limit = min(tail_bytes or MAX_LOG_TAIL_BYTES, MAX_LOG_TAIL_BYTES)
    return max(position, file_size - response_limit)


def seek_log_start(log_file, position, discard_partial_line=False):
    """Seek to a log offset, skipping only an incomplete leading line."""
    log_file.seek(position)
    if discard_partial_line is False or position == 0:
        return

    log_file.seek(position - 1)
    if log_file.read(1) != b"\n":
        log_file.seek(position)
        log_file.readline()
    else:
        log_file.seek(position)


def get_assets_folder():
    repository_assets = Path(__file__).resolve().parents[2] / "assets"
    if repository_assets.is_dir():
        return str(repository_assets)

    return str(Path().absolute() / "assets")


def _read_bytes_under(lock, path):
    """The bytes of ``path``, read with ``lock`` held: the lock the miner
    holds while it replaces the file. On Windows, replacing a file another
    handle has open fails, so a dashboard read that overlapped the replace
    would make the miner's write fail. Only the read holds the lock, never
    the parse."""

    with lock:
        with open(path, "rb") as file:
            return file.read()


def _chart_path(streamer):
    """The file of a name streamers_available() returned."""

    return os.path.join(
        Settings.analytics_path, chart_file_name(streamer.removesuffix(".json"))
    )


def streamers_available():
    """``<username>.json`` of every streamer with a chart. That is the name
    the dashboard uses; the file itself has another one when a report file
    already has that name (see ``_chart_path``)."""

    path = Settings.analytics_path
    available = [
        f"{username}.json"
        for f in os.listdir(path)
        if (username := chart_username(f)) is not None
        and os.path.isfile(os.path.join(path, f))
    ]
    logger.debug("Analytics points scan path='%s' files=%s", path, sorted(available))
    return available


def _in_balance_order(entries):
    """Chart ``entries`` (each with a numeric ``x``) by time, so that the last
    one holds the current balance.

    ``x`` has second resolution, and two payouts of the same second can be
    recorded in reverse, so neither the first nor the last recorded entry of
    a second is always the current one. Only a "Spent" entry lowers the
    balance: between spends, a second's entries are ordered by balance."""

    # Per second: the file needn't be in time order.
    spends: dict[float, int] = {}
    keyed = []
    for entry in entries:
        x = entry["x"]
        spends[x] = spends.get(x, 0) + (entry.get("z") == "Spent")
        keyed.append(((x, spends[x], _number_or_zero(entry.get("y"))), entry))
    keyed.sort(key=lambda item: item[0])
    return [entry for _, entry in keyed]


def filter_datas(start_date, end_date, datas):
    # Note: https://stackoverflow.com/questions/4676195/why-do-i-need-to-multiply-unix-timestamps-by-1000-in-javascript
    if not isinstance(datas, dict):
        datas = {}

    start_date = (
        datetime.strptime(start_date, "%Y-%m-%d").timestamp() * 1000
        if start_date is not None
        else 0
    )
    end_date = (
        datetime.strptime(end_date, "%Y-%m-%d")
        if end_date is not None
        else datetime.now()
    ).replace(hour=23, minute=59, second=59).timestamp() * 1000

    raw_series = datas.get("series", [])
    original_series = raw_series if isinstance(raw_series, list) else []
    if not isinstance(datas.get("annotations", []), list):
        datas["annotations"] = []

    if original_series:
        datas["series"] = _in_balance_order(
            entry
            for entry in original_series
            if isinstance(entry, dict)
            and _is_number(entry.get("x"))
            and start_date <= entry.get("x", -1) <= end_date
        )
    else:
        datas["series"] = []

    # If no data is found within the timeframe, that usually means the streamer hasn't streamed within that timeframe
    # We create a series that shows up as a straight line on the dashboard, with 'No Stream' as labels
    if len(datas["series"]) == 0:
        if len(original_series) == 0:
            datas["series"] = []
            if "annotations" not in datas:
                datas["annotations"] = []
            return datas

        # Attempt to get the last known balance from before the provided timeframe
        earlier_entries = [
            entry
            for entry in original_series
            if isinstance(entry, dict)
            and _is_number(entry.get("x"))
            and 0 <= entry["x"] <= start_date
        ]
        if earlier_entries == []:
            datas["series"] = []
            datas["annotations"] = []
            return datas
        last_balance = _number_or_zero(_in_balance_order(earlier_entries)[-1].get("y"))

        datas["series"] = [
            {"x": start_date, "y": last_balance, "z": "No Stream"},
            {"x": end_date, "y": last_balance, "z": "No Stream"},
        ]

    raw_annotations = datas.get("annotations", [])
    if isinstance(raw_annotations, list) and raw_annotations:
        datas["annotations"] = sorted(
            (
                annotation
                for annotation in raw_annotations
                if isinstance(annotation, dict)
                and _is_number(annotation.get("x"))
                and start_date <= annotation.get("x", -1) <= end_date
            ),
            key=lambda annotation: annotation.get("x", 0),
        )
    else:
        datas["annotations"] = []

    return datas


def read_json(streamer, return_response=True):
    start_date = request.args.get("startDate", type=str)
    end_date = request.args.get("endDate", type=str)

    streamer = streamer if streamer.endswith(".json") else f"{streamer}.json"

    # Only files returned by streamers_available() may be read. Besides
    # preventing path traversal (e.g. "..\\..\\x" on Windows), this keeps
    # non-streamer analytics files out of this endpoint.
    if streamer not in streamers_available():
        error_message = f"File '{streamer}' not found."
        logger.error(error_message)
        if return_response:
            return Response(
                json.dumps({"error": error_message}),
                status=404,
                mimetype="application/json",
            )
        else:
            return {"error": error_message}

    try:
        raw = _read_bytes_under(ANALYTICS_FILE_MUTEX, _chart_path(streamer))
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        # The parser's position details stay in the log; the client only
        # learns that the file could not be read.
        logger.error(f"Error decoding JSON in file '{streamer}': {e}")
        error_message = f"Analytics data in '{streamer}' could not be read."
        if return_response:
            return Response(
                json.dumps({"error": error_message}),
                status=500,
                mimetype="application/json",
            )
        else:
            return {"error": error_message}

    # Handle filtering data, if applicable
    filtered_data = filter_datas(start_date, end_date, data)
    if return_response:
        return Response(
            json.dumps(filtered_data), status=200, mimetype="application/json"
        )
    else:
        return filtered_data


def get_streamer_summary(streamer):
    """Read the latest points record without running the chart-data pipeline."""
    file_path = _chart_path(streamer)
    try:
        raw = _read_bytes_under(ANALYTICS_FILE_MUTEX, file_path)
        series = json.loads(raw.decode("utf-8")).get("series", []) or []
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, AttributeError) as error:
        logger.error("Unable to read analytics summary '%s': %s", file_path, error)
        return {"points": 0, "last_activity": 0}

    if not isinstance(series, list):
        series = []

    ordered = _in_balance_order(
        entry
        for entry in series
        if isinstance(entry, dict) and _is_number(entry.get("x"))
    )
    if not ordered:
        return {"points": 0, "last_activity": 0}
    latest = ordered[-1]
    return {
        "points": _number_or_zero(latest.get("y")),
        "last_activity": latest["x"],
    }


def json_all():
    cached = response_cache.get("json_all")
    if cached is not None:
        return Response(cached, status=200, mimetype="application/json")

    payload = json.dumps(
        [
            {
                # removesuffix, not strip: strip(".json") also eats those
                # letters from the name itself ("jackson" became "jack").
                "name": streamer.removesuffix(".json"),
                "data": read_json(streamer, return_response=False),
            }
            for streamer in streamers_available()
        ]
    )
    response_cache.set("json_all", payload)
    return Response(payload, status=200, mimetype="application/json")


def drops_by_category():
    drops_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
    if os.path.isfile(drops_file) is False:
        logger.warning("Analytics Drops file not found: '%s'", drops_file)
        return Response(
            json.dumps({"categories": {}, "drops": []}),
            status=200,
            mimetype="application/json",
        )

    try:
        # Read under the lock the miner replaces the file under (Windows
        # can't replace a file that is open here); parsed after.
        with DROPS_FILE_MUTEX:
            with open(drops_file, "rb") as file:
                raw = file.read()
        data = json.loads(raw.decode("utf-8"))
        require_shape(data, ("drops",))
    except (*UNREADABLE_ERRORS, OSError) as error:
        logger.error("Unable to read analytics Drops file '%s': %s", drops_file, error)
        return Response(
            json.dumps({"categories": {}, "drops": []}),
            status=200,
            mimetype="application/json",
        )

    # An item that isn't an object is no row to show; the others are.
    drops = [drop for drop in data.get("drops", []) if isinstance(drop, dict)]
    grouped: dict[str, list[Any]] = {}
    for drop in drops:
        category = drop.get("category", "Unknown")
        if category not in grouped:
            grouped[category] = []
        grouped[category].append(drop)

    logger.debug(
        "Analytics Drops response path='%s' drops=%d categories=%d",
        drops_file,
        len(drops),
        len(grouped),
    )

    return Response(
        json.dumps({"categories": grouped, "drops": drops}),
        status=200,
        mimetype="application/json",
    )


def now_watching():
    now_watching_file = os.path.join(Settings.analytics_path, "now_watching.json")
    try:
        mtime = os.path.getmtime(now_watching_file)
    except OSError:
        mtime = None

    # Key the cache by the file's mtime (rather than a fixed key) so a
    # write from the miner is visible on the very next poll instead of
    # waiting out the shared cache's TTL - this endpoint is polled on the
    # fast log-tail cadence specifically to reflect live state.
    cache_key = f"now_watching:{mtime}"
    cached = response_cache.get(cache_key)
    if cached is not None:
        return Response(cached, status=200, mimetype="application/json")

    entries = []
    if mtime is not None:
        try:
            raw = _read_bytes_under(NOW_WATCHING_FILE_MUTEX, now_watching_file)
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, list):
                entries = data
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as error:
            logger.error(
                "Unable to read analytics Now Watching file '%s': %s",
                now_watching_file,
                error,
            )
            entries = []

    payload = json.dumps(entries)
    response_cache.set(cache_key, payload)
    return Response(payload, status=200, mimetype="application/json")


def _dashboard_prefs_path():
    # analytics_path is only ever set once analytics setup actually runs
    # (TwitchChannelPointsMiner.__init__) - unset here means there's nowhere
    # sane to read or write, not an error case callers need to handle
    # separately.
    analytics_path = getattr(Settings, "analytics_path", None)
    if not analytics_path:
        return None
    return os.path.join(analytics_path, DASHBOARD_PREFS_FILENAME)


def read_dashboard_prefs():
    path = _dashboard_prefs_path()
    if path is None:
        return {}
    with DASHBOARD_PREFS_LOCK:
        return _read_dashboard_prefs_file(path)


def _read_dashboard_prefs_file(path):
    """The saved preferences; {} when there are none or the file can't be
    read. The caller holds DASHBOARD_PREFS_LOCK."""
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: value
        for key, value in data.items()
        if key in ALLOWED_DASHBOARD_PREF_KEYS and isinstance(value, str)
    }


def index(refresh=5, days_ago=7, log_poll_interval=5, miner_instance=None):
    assets_folder = get_assets_folder()
    asset_files = (
        "script.js",
        "style.css",
        "dark-theme.css",
        "history.js",
        "history.css",
        "history_settings.js",
        "source_settings.js",
        "config_edits.js",
        "streamer_settings.js",
    )
    asset_version = max(
        os.path.getmtime(os.path.join(assets_folder, filename))
        for filename in asset_files
        if os.path.isfile(os.path.join(assets_folder, filename))
    )
    latest_version = getattr(Settings, "latest_release_version", None)
    dismissed_version = request.cookies.get(UPDATE_DISMISSAL_COOKIE)
    return render_template(
        "charts.html",
        refresh=(refresh * 60 * 1000),
        daysAgo=days_ago,
        logPollInterval=(log_poll_interval * 1000),
        dateFormat=Settings.logger.date_format,
        assetVersion=int(asset_version),
        currentVersion=__version__,
        latestVersion=latest_version,
        updateInstructions=getattr(Settings, "update_instructions", None),
        updateReleaseUrl=f"{GITHUB_REPOSITORY_URL}/releases/latest",
        showUpdateBanner=(
            latest_version is not None and dismissed_version != latest_version
        ),
        updateDismissalCookie=UPDATE_DISMISSAL_COOKIE,
        dashboardPrefs=read_dashboard_prefs(),
        buildCommit=os.environ.get(BUILD_COMMIT_ENV_VAR),
        minerInstance=miner_instance,
    )


def dashboard_prefs():
    """Persist one charts.html display preference server-side - the
    fallback safeStorage in charts.html uses when this page's own
    localStorage is blocked (see the module-level comment on
    ALLOWED_DASHBOARD_PREF_KEYS). `value: null` removes the key, matching
    localStorage.removeItem's contract.
    """
    payload = request.get_json(silent=True) or {}
    key = payload.get("key")
    value = payload.get("value", "__missing__")
    if key not in ALLOWED_DASHBOARD_PREF_KEYS or value == "__missing__":
        return Response(
            json.dumps({"error": "Unknown preference."}),
            status=400,
            mimetype="application/json",
        )
    if value is not None and (
        not isinstance(value, str) or len(value) > MAX_DASHBOARD_PREF_VALUE_LENGTH
    ):
        return Response(
            json.dumps({"error": "Invalid preference value."}),
            status=400,
            mimetype="application/json",
        )

    path = _dashboard_prefs_path()
    if path is None:
        # Analytics setup hasn't run yet (no analytics_path to write under) -
        # nothing to persist to, but not worth failing the request over;
        # charts.html's in-memory fallback still holds the value for the
        # rest of this session.
        return Response(json.dumps({}), status=200, mimetype="application/json")

    with DASHBOARD_PREFS_LOCK:
        prefs = _read_dashboard_prefs_file(path)
        if value is None:
            prefs.pop(key, None)
        else:
            prefs[key] = value
        # Written in place, not through a temporary file and a replace, which
        # would fail for a file bind-mounted on its own or under a read-only
        # folder. A crash mid-write leaves a file that reads as no
        # preferences, and the next change saves them again.
        try:
            with open(path, "w", encoding="utf-8") as file:
                json.dump(prefs, file)
                flush_to_disk(file)
        except OSError as error:
            logger.error("Unable to persist dashboard preferences: %s", error)
            return Response(
                json.dumps({"error": "Unable to save preference."}),
                status=500,
                mimetype="application/json",
            )

    return Response(json.dumps(prefs), status=200, mimetype="application/json")


def streamers():
    cached = response_cache.get("streamers")
    if cached is not None:
        return Response(cached, status=200, mimetype="application/json")

    available = sorted(streamers_available())
    response = []
    for streamer in available:
        summary = get_streamer_summary(streamer)
        response.append({"name": streamer, **summary})
    logger.debug(
        "Analytics points response path='%s' streamers=%d",
        Settings.analytics_path,
        len(response),
    )
    payload = json.dumps(response)
    response_cache.set("streamers", payload)
    return Response(payload, status=200, mimetype="application/json")


def delete_streamer_analytics(streamer):
    filename = streamer if streamer.endswith(".json") else f"{streamer}.json"

    # Only files returned by streamers_available() may be deleted. Besides
    # preventing path traversal, this protects non-streamer analytics files.
    if filename not in streamers_available():
        return Response(
            json.dumps({"error": f"Analytics data for '{streamer}' not found."}),
            status=404,
            mimetype="application/json",
        )

    path = _chart_path(filename)
    removal = {}

    def remove_file():
        # Runs with ANALYTICS_FILE_MUTEX held.
        try:
            os.remove(path)
        except OSError as error:
            removal["error"] = error

    # The optional History tab keeps its own copy of the streamer's points,
    # watch time and streams, so "delete analytics data" clears that too.
    # History is cleared first; if that fails the file is kept, so the delete
    # can be retried instead of reporting success with History left behind.
    history_unavailable = Response(
        json.dumps({"error": "Unable to delete streamer history. Try again shortly."}),
        status=503,
        mimetype="application/json",
    )
    # Declared here so the None fallback below type-checks.
    delete_streamer_history: Callable[..., Any] | None
    try:
        from TwitchChannelPointsMiner.history import (
            HistoryRefusedError,
            delete_streamer_history,
        )
    except Exception:
        logger.warning("Unable to load the optional History module", exc_info=True)
        delete_streamer_history = None
    if delete_streamer_history is None:
        if os.path.isfile(os.path.join(Settings.analytics_path, "history.sqlite3")):
            return history_unavailable
        with ANALYTICS_FILE_MUTEX:
            remove_file()
    else:
        try:
            delete_streamer_history(
                filename[: -len(".json")],
                database_path=os.path.join(Settings.analytics_path, "history.sqlite3"),
                remove_source=remove_file,
            )
        except HistoryRefusedError:
            # Off for the run, which History has already warned about once.
            return Response(
                json.dumps(
                    {
                        "error": "Unable to delete streamer history: its database "
                        "was written by a newer version of the miner. Update "
                        "the miner to delete this streamer."
                    }
                ),
                status=503,
                mimetype="application/json",
            )
        except Exception:
            logger.warning("Unable to delete optional streamer history", exc_info=True)
            return history_unavailable

    error = removal.get("error")
    if isinstance(error, FileNotFoundError):
        return Response(
            json.dumps({"error": f"Analytics data for '{streamer}' not found."}),
            status=404,
            mimetype="application/json",
        )
    if error is not None:
        logger.error(f"Unable to delete analytics data in '{filename}': {error}")
        return Response(
            json.dumps({"error": "Unable to delete streamer analytics data."}),
            status=500,
            mimetype="application/json",
        )

    logger.info(f"Deleted analytics data in '{filename}'")
    response_cache.clear()
    return Response(status=204)


def _config_request_refused(status):
    """The 409 for a POST whose request id a reload cancelled, or that an
    earlier POST already used (config_requests.py)."""
    if status == config_requests.CANCELLED:
        message = (
            "The dashboard stopped waiting for this change, so it was not "
            "applied. Try again."
        )
    else:
        message = "This change was already sent once, so it was not applied again."
    logger.warning("Refused a dashboard configuration request: %s", message)
    return Response(
        json.dumps({"error": message}), status=409, mimetype="application/json"
    )


def _read_web_config_for(config_file, request_id):
    """config.py's settings, plus the outcome of the write with request_id.

    The reload after a save that got no answer names that save's id. It waits
    for the write without holding CONFIG_FILE_MUTEX, which the write needs.
    Then, under the mutex, a write that still hasn't finished is cancelled
    (the write checks for that under the mutex before applying), and
    config.py is read in the same hold: an applied write is in what this
    returns, and any other never will be.
    """
    registry = config_requests.CONFIG_REQUESTS
    registry.wait(request_id, config_requests.OUTCOME_WAIT_SECONDS)
    with CONFIG_FILE_MUTEX:
        outcome = registry.settle(request_id)
        data = read_managed_web_config(config_file)
    data["request"] = outcome
    return data


def _update_web_config_for(config_file, payload, request_id):
    """Applies a POST with a request id, recording its outcome before
    CONFIG_FILE_MUTEX is released. Returns None when a reload cancelled it.

    A write that fails is recorded as failed before the mutex is released
    too: a reload whose wait ran out could otherwise take the mutex first and
    cancel it, reporting "not received in time" for a write that failed.
    """
    registry = config_requests.CONFIG_REQUESTS
    with CONFIG_FILE_MUTEX:
        if registry.cancelled(request_id):
            return None
        try:
            data = update_managed_web_config(config_file, payload)
        except ConfigEditError as error:
            registry.finish(request_id, config_requests.REFUSED, str(error))
            raise
        except Exception:
            registry.finish(
                request_id,
                config_requests.FAILED,
                "Unable to access configuration.",
            )
            raise
        registry.finish(request_id, config_requests.APPLIED)
        return data


def web_config():
    config_file = Path(Settings.config_path) / "config.py"
    # Set by the dashboard on each save, and on the reload after a save that
    # got no answer. Requests without one (older dashboards) work as before.
    if request.method == "GET":
        request_id = request.args.get(config_requests.REQUEST_ID_PARAM)
    else:
        request_id = request.headers.get(config_requests.REQUEST_ID_HEADER)
    if request_id is not None and not config_requests.valid_request_id(request_id):
        return Response(
            json.dumps({"error": "Invalid configuration request id."}),
            status=400,
            mimetype="application/json",
        )
    tracked = request.method == "POST" and request_id is not None
    if tracked:
        # Recorded before waiting for CONFIG_FILE_MUTEX, so a reload knows
        # this write is on its way.
        earlier = config_requests.CONFIG_REQUESTS.receive(request_id)
        if earlier is not None:
            return _config_request_refused(earlier)
    payload: dict[str, Any] = {}
    try:
        if request.method == "GET":
            if request_id is None:
                data = read_managed_web_config(config_file)
            else:
                data = _read_web_config_for(config_file, request_id)
        else:
            payload = request.get_json(silent=True) or {}
            if "action" not in payload and {"kind", "value"} <= set(payload):
                payload["action"] = "add"
            if request_id is None:
                data = update_managed_web_config(config_file, payload)
            else:
                data = _update_web_config_for(config_file, payload, request_id)
                if data is None:
                    return _config_request_refused(config_requests.CANCELLED)
    except ConfigEditError as error:
        logger.warning("Unable to update configuration from dashboard: %s", error)
        return Response(
            json.dumps({"error": str(error)}), status=400, mimetype="application/json"
        )
    except (OSError, TypeError, AttributeError):
        logger.exception("Unable to access dashboard-managed configuration")
        return Response(
            json.dumps({"error": "Unable to access configuration."}),
            status=500,
            mimetype="application/json",
        )
    finally:
        if tracked:
            # Any write that didn't finish above failed. Does nothing to an id
            # that already has its outcome.
            config_requests.CONFIG_REQUESTS.finish(
                request_id,
                config_requests.FAILED,
                "Unable to access configuration.",
            )
    if request.method == "POST":
        logger.info(
            "Applied %s configuration action from dashboard",
            payload.get("action"),
        )
    return Response(json.dumps(data), status=200, mimetype="application/json")


def test_web_notification(provider):
    if provider not in NOTIFICATION_SCHEMAS:
        return Response(
            json.dumps({"error": "Unknown notification provider."}),
            status=404,
            mimetype="application/json",
        )
    try:
        from TwitchChannelPointsMiner.classes.Settings import Events
        from TwitchChannelPointsMiner.runner import _load_config

        config_file = Path(Settings.config_path) / "config.py"
        config = _load_config(config_file)
        logger_settings = config.MINER_CONFIG.get("logger_settings")
        notification = (
            getattr(logger_settings, provider, None)
            if logger_settings is not None
            else None
        )
        managed = read_managed_web_config(config_file)["notifications"][provider]
        if notification is None or managed["test_available"] is not True:
            return Response(
                json.dumps({"error": "Configure and enable this notification first."}),
                status=409,
                mimetype="application/json",
            )
        event_name = str(Events.CONFIGURATION)
        if event_name not in notification.events:
            notification.events.append(event_name)
        # A notifier with send_test (Discord) sends past its delivery pauses.
        send_test = getattr(notification, "send_test", None)
        send = send_test if callable(send_test) else notification.send
        # Notifiers return a SendResult; a bare False is still handled.
        result: SendResult | bool = send(
            "This is a test notification from Twitch Channel Points Miner.",
            Events.CONFIGURATION,
        )
        if isinstance(result, tuple) and result[0] is False:
            return Response(
                json.dumps({"error": result[1]}),
                status=502,
                mimetype="application/json",
            )
        if result is False:
            return Response(
                json.dumps({"error": "The notification service rejected the test."}),
                status=502,
                mimetype="application/json",
            )
    except (
        ConfigEditError,
        OSError,
        RuntimeError,
        TypeError,
        AttributeError,
        ValueError,
    ):
        logger.exception("Unable to send %s test notification", provider)
        return Response(
            json.dumps({"error": "Unable to send test notification."}),
            status=500,
            mimetype="application/json",
        )

    logger.info("Sent %s test notification from dashboard", provider)
    return Response(
        json.dumps({"message": "Test notification sent."}),
        status=200,
        mimetype="application/json",
    )


def check_assets():
    required_files = [
        "banner.png",
        "charts.html",
        "script.js",
        "style.css",
        "dark-theme.css",
    ]
    assets_folder = get_assets_folder()
    missing_files = [
        f for f in required_files if not os.path.isfile(os.path.join(assets_folder, f))
    ]
    if missing_files:
        raise FileNotFoundError(
            f"Missing analytics assets in {assets_folder}: {', '.join(missing_files)}"
        )


response_cache = TTLResponseCache()


class AnalyticsServer(Thread):
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 5000,
        refresh: int = 5,
        days_ago: int = 7,
        username: str | None = None,
        password: str | None = None,
        log_poll_interval: int = 5,
        logs_file: str | None = None,
        trust_proxy_auth: bool = False,
        allowed_hosts: list | None = None,
        on_restart=None,
    ):
        super(AnalyticsServer, self).__init__()

        check_assets()

        if not isinstance(log_poll_interval, int) or isinstance(
            log_poll_interval, bool
        ):
            raise TypeError("Log polling interval must be an integer number of seconds")
        if not 1 <= log_poll_interval <= 180:
            raise ValueError("Log polling interval must be between 1 and 180 seconds")

        self.host = host
        self.port = port
        self.refresh = refresh
        self.days_ago = days_ago
        self.username = username
        self.password = password
        self.logs_file = logs_file
        self.trust_proxy_auth = trust_proxy_auth
        if isinstance(allowed_hosts, str):
            allowed_hosts = [allowed_hosts]
        hostnames = set()
        for position, entry in enumerate(allowed_hosts or []):
            hostname = _allowed_hostname(entry)
            if hostname:
                hostnames.add(hostname)
            else:
                # Without this, a typo only shows up as a 403 on the proxy.
                logger.warning(
                    # The entry itself is not logged: a pasted URL can carry
                    # a user name, password or token.
                    "Ignoring entry %d of ANALYTICS_CONFIG['allowed_hosts']: "
                    "it is not a host name.",
                    position + 1,
                    extra={"emoji": ":warning:"},
                )
        self.allowed_hosts = frozenset(hostnames)
        self.on_restart = on_restart
        self.shell_bypass_token = os.environ.get(SHELL_BYPASS_TOKEN_ENV_VAR)
        self.instance_id = secrets.token_hex(8)

        if host not in LOOPBACK_HOSTS and not password and not trust_proxy_auth:
            raise ValueError(
                "Analytics exposed beyond localhost requires a password "
                "(or trust_proxy_auth=True when an authenticating reverse "
                "proxy is the only way to reach it)"
            )

        def generate_log():
            if self.logs_file is None:
                return Response(
                    "File logging is disabled. Set save=True in logger_settings to see logs here.",
                    status=404,
                    mimetype="text/plain",
                    headers={"X-Log-Unavailable": "disabled"},
                )
            raw_position = request.args.get("lastIndex", "0")
            raw_tail_bytes = request.args.get("tailBytes")
            try:
                last_received_index = int(raw_position)
            except (TypeError, ValueError):
                return Response("Invalid log position.", status=400)
            if last_received_index < 0:
                return Response("Invalid log position.", status=400)

            tail_bytes = None
            if raw_tail_bytes is not None:
                try:
                    tail_bytes = int(raw_tail_bytes)
                except (TypeError, ValueError):
                    return Response("Invalid log tail size.", status=400)
                if tail_bytes <= 0 or tail_bytes > MAX_LOG_TAIL_BYTES:
                    return Response("Invalid log tail size.", status=400)

            log_file_path = self.logs_file
            try:
                file_size = os.path.getsize(log_file_path)
                requested_position = (
                    last_received_index if last_received_index <= file_size else 0
                )
                position = bounded_log_start(
                    file_size, requested_position, tail_bytes=tail_bytes
                )
                with open(log_file_path, "rb") as log_file:
                    seek_log_start(
                        log_file,
                        position,
                        discard_partial_line=position > requested_position,
                    )
                    new_log_entries = log_file.read()
                    next_position = log_file.tell()

                return Response(
                    new_log_entries,
                    status=200,
                    mimetype="text/plain",
                    headers={"X-Log-Position": str(next_position)},
                )

            except (FileNotFoundError, OSError):
                return Response(
                    "Log file not found.", status=404, mimetype="text/plain"
                )

        self.app = Flask(
            __name__,
            template_folder=get_assets_folder(),
            static_folder=get_assets_folder(),
        )

        try:
            from TwitchChannelPointsMiner.history.web import register_history

            register_history(self.app)
        except Exception:
            logger.warning("Unable to register the optional History API", exc_info=True)

        @self.app.before_request
        def require_authentication():
            # Without a password, a loopback-only dashboard is only reached as
            # localhost; any other Host name means DNS rebinding from a web
            # page. trust_proxy_auth does not disable this guard: a reverse
            # proxy that keeps the browser's Host must list that name in
            # allowed_hosts. With a password the rebound page can't
            # authenticate, so other names (e.g. a reverse proxy keeping the
            # original Host) are allowed.
            if (
                self.password is None
                and self.host in LOOPBACK_HOSTS
                and _request_hostname(request.host)
                not in LOOPBACK_HOSTS | self.allowed_hosts
            ):
                return Response(
                    json.dumps(
                        {
                            "error": (
                                "Unrecognized Host header. Use a loopback host "
                                "name, add this host name to "
                                "ANALYTICS_CONFIG['allowed_hosts'], or set an "
                                "analytics username and password to reach the "
                                "dashboard under another host name."
                            ),
                            # Already in this response's header; in the body
                            # too so the restart probe behind a proxy that
                            # drops the header still sees which process
                            # refused it (allowed_hosts can change with a
                            # restart).
                            "miner_instance": self.instance_id,
                        }
                    ),
                    status=403,
                    mimetype="application/json",
                )
            if _is_cross_site_request():
                return Response(
                    json.dumps({"error": "Cross-site request rejected."}),
                    status=403,
                    mimetype="application/json",
                )
            if request.endpoint == "miner_instance":
                # The dashboard polls this during a restart to tell the new
                # process from the old one. It returns only the instance ID
                # that every response, unauthenticated assets included,
                # already carries in its header, so it gives nothing away;
                # and the restarted process may not accept the cookie the
                # Windows shell's page was authenticated with.
                return None
            if request.endpoint == "static" and (
                os.path.splitext(request.path)[1].lower() in _STATIC_BYPASS_EXTENSIONS
            ):
                # CSS/JS/images powering the UI itself, not account data -
                # gating these behind auth has no security benefit and
                # breaks any client that can't repeat credentials on every
                # sub-resource request. A browser resends cached HTTP Basic
                # credentials automatically, but the Windows shell's
                # embedded iframe relies on a cookie set by the bypass-token
                # check below, and that cookie doesn't reliably reach these
                # same-origin requests there - leaving the page structure to
                # load (its own request carries the token) while every
                # style/script/image 401s and silently fails to apply.
                #
                # Scoped to a known-safe extension allowlist rather than the
                # whole /static/<path> route: static_folder/template_folder
                # are the same assets directory, which also holds full page
                # templates (charts.html, windows_shell.html) - those must
                # still go through the checks below like any other page.
                return None
            if self.password is None:
                if not self.trust_proxy_auth and request.path.startswith("/config"):
                    return Response(
                        json.dumps(
                            {
                                "error": (
                                    "Configure an analytics username and password "
                                    "before accessing configuration."
                                )
                            }
                        ),
                        status=403,
                        mimetype="application/json",
                    )
                return None
            if self.shell_bypass_token:
                cookie_token = request.cookies.get(SHELL_BYPASS_COOKIE)
                if cookie_token and _secret_matches(
                    cookie_token, self.shell_bypass_token
                ):
                    return None
                query_token = request.args.get("shell_token")
                if query_token and _secret_matches(
                    query_token, self.shell_bypass_token
                ):
                    # The cookie above is what authenticates every later
                    # same-origin request the dashboard's own JS makes (it
                    # has no way to repeat this query param) - persisted via
                    # the after_request hook below, once, right here.
                    g.tcpm_set_shell_bypass_cookie = True
                    return None
            authorization = request.authorization
            valid_username = authorization is not None and _secret_matches(
                authorization.username or "", self.username or ""
            )
            valid_password = authorization is not None and _secret_matches(
                authorization.password or "", self.password
            )
            if valid_username and valid_password:
                return None
            return Response(
                "Authentication required.",
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="Twitch analytics"'},
            )

        @self.app.after_request
        def persist_shell_bypass_cookie(response):
            if getattr(g, "tcpm_set_shell_bypass_cookie", False):
                response.set_cookie(
                    SHELL_BYPASS_COOKIE,
                    self.shell_bypass_token,
                    httponly=True,
                    samesite="Lax",
                )
            return response

        @self.app.after_request
        def add_miner_instance_header(response):
            response.headers[MINER_INSTANCE_HEADER] = self.instance_id
            return response

        def request_miner_restart():
            if self.on_restart is None:
                return Response(
                    json.dumps({"error": "Restart is unavailable."}),
                    status=503,
                    mimetype="application/json",
                )
            # Delayed so this response flushes before the restart lands: the
            # main loop execs the process the moment the event is set.
            Timer(RESTART_REQUEST_DELAY_SECONDS, self.on_restart).start()
            logger.info(
                "Miner restart requested from the dashboard",
                extra={"emoji": ":repeat:"},
            )
            # The instance is in the body as well as the header, since a
            # proxy may drop the header: the page then still knows which
            # process is about to go away.
            return Response(
                json.dumps({"ok": True, "miner_instance": self.instance_id}),
                status=202,
                mimetype="application/json",
            )

        def miner_instance():
            # In the body as well as the header: a proxy may drop unknown
            # headers, but it passes the body through.
            return Response(
                json.dumps({"miner_instance": self.instance_id}),
                status=200,
                mimetype="application/json",
                headers={"Cache-Control": "no-store"},
            )

        self.app.add_url_rule(
            "/",
            "index",
            index,
            defaults={
                "refresh": refresh,
                "days_ago": days_ago,
                "log_poll_interval": log_poll_interval,
                "miner_instance": self.instance_id,
            },
            methods=["GET"],
        )
        self.app.add_url_rule("/streamers", "streamers", streamers, methods=["GET"])
        self.app.add_url_rule(
            "/streamers/<string:streamer>",
            "delete_streamer_analytics",
            delete_streamer_analytics,
            methods=["DELETE"],
        )
        self.app.add_url_rule(
            "/json/<string:streamer>", "json", read_json, methods=["GET"]
        )
        self.app.add_url_rule("/json_all", "json_all", json_all, methods=["GET"])
        self.app.add_url_rule(
            "/drops_by_category",
            "drops_by_category",
            drops_by_category,
            methods=["GET"],
        )
        self.app.add_url_rule(
            "/now_watching", "now_watching", now_watching, methods=["GET"]
        )
        self.app.add_url_rule("/log", "log", generate_log, methods=["GET"])
        self.app.add_url_rule(
            "/config", "web_config", web_config, methods=["GET", "POST"]
        )
        self.app.add_url_rule(
            "/config/restart",
            "restart_miner",
            request_miner_restart,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/miner-instance", "miner_instance", miner_instance, methods=["GET"]
        )
        self.app.add_url_rule(
            "/config/notifications/<string:provider>/test",
            "test_web_notification",
            test_web_notification,
            methods=["POST"],
        )
        self.app.add_url_rule(
            "/dashboard_prefs",
            "dashboard_prefs",
            dashboard_prefs,
            methods=["POST"],
        )

    def run(self):
        # Production WSGI server instead of Flask's development server.
        # create_server() does the actual socket bind - split out from
        # waitress.serve() (which does create_server(...).run() in one call)
        # so a failed bind can be reported clearly instead of only showing up
        # as an uncaught traceback in "Exception in thread Analytics Thread",
        # and so the "running" log line below reflects a real success rather
        # than merely an intent that might fail moments later.
        from waitress.server import create_server

        try:
            server = create_server(
                self.app,
                host=self.host,
                port=self.port,
                threads=8,
                ident=None,
            )
        except OSError as error:
            if (
                error.errno in _ADDRESS_IN_USE_ERRNOS
                or getattr(error, "winerror", None) == 10048
            ):
                logger.error(
                    f"Could not start the analytics dashboard on "
                    f"http://{self.host}:{self.port}/ ({error}). Another program "
                    "(or a previous copy of this app still running in the "
                    "background) is probably already using that port - close it, "
                    "or set a different 'port' under ANALYTICS_CONFIG in your "
                    "config file and restart. Mining will continue without the "
                    "dashboard.",
                    extra={"emoji": ":warning:"},
                )
            else:
                logger.error(
                    f"Could not start the analytics dashboard on "
                    f"http://{self.host}:{self.port}/ ({error}). Check 'host' and "
                    "'port' under ANALYTICS_CONFIG in your config file and restart. "
                    "Mining will continue without the dashboard.",
                    extra={"emoji": ":warning:"},
                )
            return

        logger.info(
            f"Analytics running on http://{self.host}:{self.port}/",
            extra={"emoji": ":globe_with_meridians:"},
        )
        server.run()
