# -*- coding: utf-8 -*-

"""Source-preserving edits for dashboard-managed Python configuration."""

import ast
import codecs
import collections
import contextlib
import errno
import functools
import json
import logging
import math
import os
import re
import stat
import string
import tempfile
import threading
import tokenize
import types
from pathlib import Path
from typing import Any, cast

from TwitchChannelPointsMiner.config_migration import (
    WEB_CONFIG_FILENAME,
    import_binding,
    module_header_end,
    name_may_change,
    read_followers_flag,
    rebound_names,
)
from TwitchChannelPointsMiner.config_types import (
    ManagedNotification,
    ManagedStreamer,
    ManagedWebConfig,
    NotificationProvider,
    NotificationSchema,
    SourceName,
)
from TwitchChannelPointsMiner.history import (
    DEFAULT_RETENTION_DAYS,
    RETENTION_ENV_VAR,
    parse_retention_days,
)

logger = logging.getLogger(__name__)

# Held by every public writer of config.py for its whole read-modify-write,
# so one can't write over another's change with an older copy. Reentrant:
# update_managed_web_config runs migrate_web_config while holding it.
CONFIG_FILE_MUTEX = threading.RLock()
# The config.py bytes of the edit this thread has open (see _config_edit).
_STAGED_CONFIG = threading.local()
# History's own default and variable name, so the box shows what it reads.
HISTORY_RETENTION_DEFAULT = DEFAULT_RETENTION_DAYS
HISTORY_RETENTION_ENV_VAR = RETENTION_ENV_VAR
# The most the Config tab saves for History's retention (0 keeps raw rows
# forever); the cap catches typos.  A larger value set in config.py is shown
# but can't be typed in the box.
HISTORY_RETENTION_MAX_DAYS = 36500
STREAMER_RE = re.compile(r"^[A-Za-z0-9_]{1,25}$")
# What StreamerSettings.default() and BetSettings.default() fill in for a
# setting nothing sets. Kept here rather than imported, so reading config.py
# doesn't load the miner's classes; tests check they match.
DEFAULT_GIFT_SUB_MESSAGE = "Thanks for the sub!"
MAX_GIFT_SUB_MESSAGE_LENGTH = 500
BET_SETTING_DEFAULTS: dict[str, Any] = {
    "strategy": "SMART",
    "percentage": 5,
    "percentage_gap": 20,
    "max_points": 50000,
    "minimum_points": 0,
    "stealth_mode": False,
    "delay_mode": "FROM_END",
    "delay": 6,
    "filter_condition": None,
}
BET_SETTING_NAMES = set(BET_SETTING_DEFAULTS)
# The bet fields the dialog can hand back to streamer_settings: None removes
# the streamer's own value. A None filter is a value of its own (no filter,
# unless streamer_settings sets one), so it isn't one of them.
BET_INHERITABLE_FIELDS = BET_SETTING_NAMES - {"filter_condition"}
# BetSettings' parameters in order, for a config that passes them positionally.
BET_POSITIONAL_FIELDS = (
    "strategy",
    "percentage",
    "percentage_gap",
    "max_points",
    "minimum_points",
    "stealth_mode",
    "filter_condition",
    "delay",
    "delay_mode",
)
STREAMER_SETTING_DEFAULTS: dict[str, Any] = {
    "favorite": False,
    "make_predictions": True,
    "follow_raid": True,
    "claim_drops": True,
    "claim_moments": True,
    "watch_streak": True,
    "community_goals": False,
    "chat": "ONLINE",
    "gift_sub_thanks": False,
    "gift_sub_message": DEFAULT_GIFT_SUB_MESSAGE,
    "points_limit": None,
    "streak_only": False,
    "bet": BET_SETTING_DEFAULTS,
}
STREAMER_SETTING_NAMES = set(STREAMER_SETTING_DEFAULTS)
STREAMER_BOOLEAN_SETTINGS = {
    "favorite",
    "make_predictions",
    "follow_raid",
    "claim_drops",
    "claim_moments",
    "watch_streak",
    "community_goals",
    "gift_sub_thanks",
}
# The members of the enums in classes/entities/Bet.py a bet setting names.
BET_STRATEGIES = (
    "MOST_VOTED",
    "HIGH_ODDS",
    "PERCENTAGE",
    "SMART_MONEY",
    "SMART",
    *(f"NUMBER_{number}" for number in range(1, 9)),
)
BET_DELAY_MODES = ("FROM_START", "FROM_END", "PERCENTAGE")
BET_ENUM_FIELDS = {
    "strategy": ("Strategy", BET_STRATEGIES),
    "delay_mode": ("DelayMode", BET_DELAY_MODES),
}
# FilterCondition: by is an OutcomeKeys attribute (whose value is the
# lower-case name) and where a Condition member.
FILTER_OUTCOME_KEYS = (
    "PERCENTAGE_USERS",
    "ODDS_PERCENTAGE",
    "ODDS",
    "TOP_POINTS",
    "TOTAL_USERS",
    "TOTAL_POINTS",
    "DECISION_USERS",
    "DECISION_POINTS",
)
FILTER_CONDITIONS = ("GT", "LT", "GTE", "LTE")
FILTER_CONDITION_FIELDS = ("by", "where", "value")
BET_IMPORT_MODULE = "TwitchChannelPointsMiner.classes.entities.Bet"
STREAMER_IMPORT_MODULE = "TwitchChannelPointsMiner.classes.entities.Streamer"
CHAT_IMPORT_MODULE = "TwitchChannelPointsMiner.classes.Chat"
BET_IMPORT_NAMES = (
    "BetSettings",
    "Condition",
    "DelayMode",
    "FilterCondition",
    "OutcomeKeys",
    "Strategy",
)
CATEGORY_SORTS = {
    "ORDER",
    "VIEWERS_DESC",
    "VIEWERS_ASC",
    "STARTED_AT_DESC",
    "STARTED_AT_ASC",
    "RANDOM",
}
CHAT_PRESENCES = {"ALWAYS", "NEVER", "ONLINE", "OFFLINE"}
LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
SOURCE_NAMES = {"streamers", "followers", "categories", "badges", "wildcard_categories"}
# Ordered UI-name -> StreamerSource enum-name mapping, shared between the
# read side (building source_order) and the write side (update_sources) so
# the two can't silently drift out of sync.
SOURCE_ENUM_BY_NAME = {
    "streamers": "STREAMERS",
    "followers": "FOLLOWERS",
    "categories": "CATEGORIES",
    "badges": "BADGES",
    "wildcard_categories": "WILDCARD_CATEGORIES",
}
# Each source's own on/off setting in MINE_CONFIG, and its value when the key
# is missing. streamer_source_priority sets only the order.
SOURCE_SWITCHES: dict[SourceName, tuple[str, bool]] = {
    "streamers": ("streamers_enabled", True),
    "followers": ("followers", False),
    "categories": ("categories_enabled", True),
    "badges": ("auto_mine_badge_drops", False),
    "wildcard_categories": ("wildcard_categories", False),
}
# Whether followed channels that aren't in STREAMERS get watch streaks. When
# it is missing, a non-empty streamer_source_priority that leaves
# StreamerSource.FOLLOWERS out turns them off, as it did before this setting.
FOLLOWERS_WATCH_STREAK_KEY = "followers_watch_streak"
# The MINE_CONFIG keys a stream source save can write: the source switches,
# the Followers watch streak setting, then the Category Drops override.
SOURCE_FLAG_KEYS = (
    *(key for key, _default in SOURCE_SWITCHES.values()),
    FOLLOWERS_WATCH_STREAK_KEY,
    "category_drops_override_streamers",
)
# The wildcard pass for quests outside `categories`. A stream source save
# writes it too, but it is editable on its own (wildcard_quests_editable):
# config.py files from before it was added have no literal entry, so a
# computed key or ** mapping in MINE_CONFIG would otherwise make every
# switch read-only.
WILDCARD_QUESTS_KEY = "wildcard_quests"
# The sources the miner ran whatever the priority list said, before they had
# their own settings. A web-config.json saved then is migrated the old way.
LEGACY_ALWAYS_ON_SOURCES: tuple[SourceName, ...] = ("streamers", "categories")
# Sources that find nothing while another MINE_CONFIG setting is off: the
# setting, its default, and what the dashboard says about it. Badge campaigns
# are found only by the badge catalog's worker, and wildcard categories only
# by the Drops-only channels pass.
SOURCE_PREREQUISITES = {
    "badges": (
        "drop_badge_catalog",
        True,
        "Badge campaigns need MINE_CONFIG['drop_badge_catalog'] set to True.",
    ),
    "wildcard_categories": (
        "category_drops_enabled",
        True,
        "Wildcard categories need MINE_CONFIG['category_drops_enabled'] "
        "set to True.",
    ),
}
DEFAULT_SOURCE_ORDER = tuple(SOURCE_ENUM_BY_NAME)
NOTIFICATION_SCHEMAS: dict[NotificationProvider, NotificationSchema] = {
    "telegram": {
        "fields": ("chat_id", "message_thread_id", "disable_notification", "events"),
        "secrets": ("token",),
    },
    "discord": {
        "fields": ("events", "embeds", "rate_limit", "drop_repeats"),
        "secrets": ("webhook_api",),
    },
    "webhook": {"fields": ("method", "events"), "secrets": ("endpoint",)},
    "email": {
        "fields": (
            "host",
            "port",
            "username",
            "sender",
            "recipients",
            "use_ssl",
            "starttls",
            "events",
        ),
        "secrets": ("password",),
    },
    "matrix": {
        "fields": ("username", "homeserver", "room_id", "events"),
        "secrets": ("password",),
    },
    "pushover": {
        "fields": ("priority", "sound", "events"),
        "secrets": ("userkey", "token"),
    },
    "gotify": {"fields": ("priority", "events"), "secrets": ("endpoint",)},
    "ntfy": {
        "fields": ("server_url", "priority", "tags", "events"),
        "secrets": ("topic", "token"),
    },
}
NOTIFICATION_REQUIRED = {
    "telegram": {"chat_id", "token"},
    "discord": {"webhook_api"},
    "webhook": {"endpoint"},
    "email": {"host", "port", "sender", "recipients"},
    "matrix": {"username", "password", "homeserver", "room_id"},
    "pushover": {"userkey", "token"},
    "gotify": {"endpoint"},
    "ntfy": {"topic"},
}
# Every constructor argument without a default. Enabling a notifier without
# one would write a call that raises TypeError, so the miner wouldn't start.
# Unlike NOTIFICATION_REQUIRED, an empty events list counts as given here.
NOTIFICATION_CONSTRUCTOR_REQUIRED = {
    "telegram": {"chat_id", "token", "events"},
    "discord": {"webhook_api", "events"},
    "webhook": {"endpoint", "method", "events"},
    "email": {"host", "port", "sender", "recipients", "events"},
    "matrix": {"username", "password", "homeserver", "room_id", "events"},
    "pushover": {"userkey", "token", "priority", "sound", "events"},
    "gotify": {"endpoint", "priority", "events"},
    "ntfy": {"topic", "events"},
}
# Constructor defaults the dashboard must show when a config omits the field.
# The form renders a missing boolean as unchecked and saves every checkbox,
# so re-saving an Email notifier would otherwise write starttls=False and
# send SMTP credentials in cleartext.
NOTIFICATION_FIELD_DEFAULTS = {
    "discord": {"embeds": False, "rate_limit": False, "drop_repeats": False},
    "email": {"use_ssl": False, "starttls": True},
}
# Notifier settings the dashboard edits as checkboxes.
NOTIFICATION_BOOL_FIELDS = (
    "disable_notification",
    "use_ssl",
    "starttls",
    "embeds",
    "rate_limit",
    "drop_repeats",
)
NOTIFICATION_POSITIONAL_FIELDS = {
    "telegram": (
        "chat_id",
        "token",
        "events",
        "disable_notification",
        "message_thread_id",
    ),
    "discord": ("webhook_api", "events", "embeds", "rate_limit", "drop_repeats"),
    "webhook": ("endpoint", "method", "events", "timeout"),
    "email": (
        "host",
        "port",
        "sender",
        "recipients",
        "events",
        "username",
        "password",
        "use_ssl",
        "starttls",
        "timeout",
    ),
    "matrix": ("username", "password", "homeserver", "room_id", "events"),
    "pushover": ("userkey", "token", "priority", "sound", "events"),
    "gotify": ("endpoint", "priority", "events"),
    "ntfy": (
        "topic",
        "events",
        "server_url",
        "token",
        "priority",
        "tags",
        "timeout",
    ),
}


def _holding_config_mutex(function):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with CONFIG_FILE_MUTEX:
            return function(*args, **kwargs)

    return wrapper


class ConfigEditError(ValueError):
    pass


def _assignment(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in node.targets
        ):
            return node.value
    return None


def _dict_item(node, key_name):
    """The value of a literal dict entry, or None without one.

    Python keeps the last of repeated keys, so this returns the last entry
    for key_name: the one the miner uses, and the one edits must change.
    """
    if not isinstance(node, ast.Dict):
        return None
    for key, value in reversed(list(zip(node.keys, node.values))):
        if isinstance(key, ast.Constant) and key.value == key_name:
            return value
    return None


def _config_lists(source):
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise ConfigEditError(f"Configuration cannot be parsed: {error.msg}") from error
    streamers = _assignment(tree, "STREAMERS")
    categories = _dict_item(_assignment(tree, "MINE_CONFIG"), "categories")
    if not isinstance(streamers, ast.List):
        raise ConfigEditError(
            "STREAMERS must be a literal list to edit it in the web UI."
        )
    if not isinstance(categories, ast.List):
        raise ConfigEditError(
            "MINE_CONFIG['categories'] must be a literal list to edit it in the web UI."
        )
    return tree, streamers, categories


def _streamer_value(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Streamer"
    ):
        if (
            node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            return node.args[0].value
        for keyword in node.keywords:
            if (
                keyword.arg == "username"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            ):
                return keyword.value.value
    return None


def _source_flag_unreadable(mine_node, key):
    """Whether a MINE_CONFIG setting is set to something other than True/False.

    The miner turns these on only when the value is True itself, which an
    expression such as 1 or bool(x) can't be read for.
    """
    value = _dict_item(mine_node, key) if isinstance(mine_node, ast.Dict) else None
    return value is not None and not (
        isinstance(value, ast.Constant) and isinstance(value.value, bool)
    )


def _require_source_flag_editable(mine_node, key):
    """Refuse a stream source save that writes MINE_CONFIG[key] when the
    dashboard can't read or change the value the miner uses."""
    # A later ** mapping or computed key would make the miner use another
    # value.
    _require_dict_edit_allowed(mine_node, "MINE_CONFIG", key)
    # The dashboard shows such a switch read-only; a save must not replace a
    # value it couldn't show.
    if _source_flag_unreadable(mine_node, key):
        raise ConfigEditError(
            f"MINE_CONFIG[{key!r}] in config.py isn't True or False, so "
            "the dashboard can't tell whether it is on. Edit it in "
            "config.py instead."
        )


def _source_flag_true(mine_node, key, default=False):
    """Whether a MINE_CONFIG entry is True, read from its own node.

    Read per entry, not from the whole dict: one key the reader can't
    represent, such as str("x"), would hide every setting.
    """
    value = _dict_item(mine_node, key) if isinstance(mine_node, ast.Dict) else None
    if value is None:
        return default
    return isinstance(value, ast.Constant) and value.value is True


def _require_config_dicts_unchanged(tree, names=("MINER_CONFIG", "MINE_CONFIG")):
    """Refuse when config.py may change a settings dict after building it.

    The dashboard reads and edits the dict's literal entries, but the miner
    gets the dict as the whole file leaves it (see name_may_change).
    """
    for name in names:
        if name_may_change(tree, name):
            raise ConfigEditError(
                f"config.py uses or replaces {name} after setting it, so the "
                "dashboard can't tell which stream source settings the miner "
                "gets. Edit them in config.py instead."
            )


def _followers_unlisted(priority_node):
    """Whether a non-empty literal priority list leaves Followers out."""
    return (
        isinstance(priority_node, (ast.List, ast.Tuple))
        and bool(priority_node.elts)
        and "FOLLOWERS" not in _listed_source_members(priority_node)
    )


def _followers_watch_streaks_off(priority_node, mine_node):
    """Whether followed channels not in STREAMERS get no watch streaks.

    MINE_CONFIG["followers_watch_streak"] decides when it is set. Without it
    the miner keeps the older rule: a non-empty list that leaves
    StreamerSource.FOLLOWERS out turns the streaks off.
    """
    if not _followers_watch_streak_unset(mine_node):
        return not _source_flag_true(mine_node, FOLLOWERS_WATCH_STREAK_KEY)
    # The list's rule only applies while Followers is on: a save that turns
    # it on writes followers_watch_streak True (see _update_sources).
    return _followers_unlisted(priority_node) and _source_flag_true(
        mine_node, "followers"
    )


def _followers_watch_streak_unset(mine_node):
    """Whether followers_watch_streak is missing or None: the list decides."""
    value = _dict_item(mine_node, FOLLOWERS_WATCH_STREAK_KEY)
    return value is None or (isinstance(value, ast.Constant) and value.value is None)


def _source_order(priority_node):
    """The sources' UI names in the order the miner runs them.

    A missing, None or empty list is the default order. Any other list is
    read as the miner reads it: each StreamerSource once, then the rest in
    the default order.
    """
    if isinstance(priority_node, (ast.List, ast.Tuple)) and priority_node.elts:
        source_priority = _listed_source_members(priority_node)
    else:
        source_priority = list(SOURCE_ENUM_BY_NAME.values())
    ui_name_by_enum = {enum: name for name, enum in SOURCE_ENUM_BY_NAME.items()}
    order = []
    for member in source_priority:
        # Once each: a repeated member would make two rows of one source.
        if member in ui_name_by_enum and ui_name_by_enum[member] not in order:
            order.append(ui_name_by_enum[member])
    return order + [name for name in DEFAULT_SOURCE_ORDER if name not in order]


def _locked_sources(mine_node):
    """The sources whose prerequisite setting is off, in SOURCE_PREREQUISITES."""
    return [
        name
        for name, (key, default, _message) in SOURCE_PREREQUISITES.items()
        if not _source_flag_true(mine_node, key, default)
    ]


def _listed_source_members(node):
    """The StreamerSource member names in a literal priority list, in order.

    The miner skips anything in the list that isn't a StreamerSource, such as
    the string "CATEGORIES", so the dashboard does too.
    """
    if not isinstance(node, (ast.List, ast.Tuple)):
        return []
    members = set(SOURCE_ENUM_BY_NAME.values())
    return [
        item.attr
        for item in node.elts
        if isinstance(item, ast.Attribute) and item.attr in members
    ]


def _simple_value(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_simple_value(item) for item in node.elts]
    if isinstance(node, ast.Dict):
        try:
            return {
                _simple_value(key): _simple_value(value)
                for key, value in zip(node.keys, node.values)
            }
        except TypeError:
            # A key the reader can't hash, e.g. a tuple, read as a list.
            return None
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return {
            "__call__": getattr(node.func, "id", getattr(node.func, "attr", "")),
            "__args__": [_simple_value(item) for item in node.args],
            **{
                keyword.arg: _simple_value(keyword.value)
                for keyword in node.keywords
                if keyword.arg is not None
            },
        }
    return None


def read_config_literal(source, assignment_name, key=None, default=None):
    """Read a literal config value without executing the configuration.

    Optionally select a key from a literal dictionary assignment. Missing
    values and non-literal expressions return default; invalid Python raises
    SyntaxError so callers can distinguish an unreadable configuration.
    """
    node = _assignment(ast.parse(source), assignment_name)
    if key is not None:
        node = _dict_item(node, key)
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        return default


def _forget_unknown(settings, unknown, stand_ins):
    """Give the settings the dashboard can't read the values of stand_ins
    (a settings dict) instead of what was read: the dialog shows them as
    unknown anyway, and a literal such as 1e999 would make the reply
    invalid JSON."""
    settings["bet"] = dict(settings["bet"])
    for key in unknown:
        if key.startswith("bet."):
            field = key[len("bet.") :]
            settings["bet"][field] = stand_ins["bet"][field]
        else:
            settings[key] = stand_ins[key]


def _streamer_bet_node(node):
    """The bet argument of a Streamer(...) entry's StreamerSettings(...), or
    None. Read without refusing anything, for display."""
    if not isinstance(node, ast.Call):
        return None
    keyword = _call_keyword(node, "settings")
    settings = keyword.value if keyword is not None else None
    if settings is None and len(node.args) > 1:
        settings = node.args[1]
    if not isinstance(settings, ast.Call):
        return None
    keyword = _call_keyword(settings, "bet")
    return keyword.value if keyword is not None else None


def _own_bet_fields(node):
    """The bet fields a streamers entry sets itself (to something other than
    None), or None when the dashboard can't tell which they are."""
    if not isinstance(node, ast.Call):
        # A plain username inherits every setting.
        return set()
    try:
        settings = _settings_argument(node)
    except ConfigEditError:
        return None
    if settings is None or _is_none(settings):
        return set()
    keyword = _call_keyword(settings, "bet")
    keywords = _bet_keywords(keyword.value if keyword is not None else None)
    if keywords is _UNREADABLE:
        return None
    return {field for field, value in (keywords or {}).items() if not _is_none(value)}


def _inherited_bet_keys(node):
    """The bet fields (as "bet.<field>") a streamers entry leaves to
    streamer_settings, among those the dialog can hand back to it."""
    own = _own_bet_fields(node)
    if own is None:
        return set()
    return {f"bet.{field}" for field in BET_INHERITABLE_FIELDS - own}


def _base_web_config(config_path: str | os.PathLike[str]) -> ManagedWebConfig:
    from TwitchChannelPointsMiner.classes.Settings import Events

    source = _read_config_source(config_path)
    tree, streamer_nodes, category_nodes = _config_lists(source)
    miner = _simple_value(_assignment(tree, "MINER_CONFIG")) or {}
    mine = _simple_value(_assignment(tree, "MINE_CONFIG")) or {}
    analytics_node = _assignment(tree, "ANALYTICS_CONFIG")
    global_streamer_settings = miner.get("streamer_settings") or {}
    effective_streamer_defaults = dict(STREAMER_SETTING_DEFAULTS)
    effective_streamer_defaults.update(
        {
            name: global_streamer_settings[name]
            for name in STREAMER_SETTING_NAMES - {"bet"}
            if name in global_streamer_settings
            and global_streamer_settings[name] is not None
        }
    )
    inherited_unknown = _inherited_unknown_keys(tree)
    # The bet's fields are inherited one by one (copy_values_if_none), so it
    # is read from the source rather than as a single value.
    defaults_node = _streamer_defaults_node(tree, require_readable=False)
    effective_streamer_defaults["bet"] = {
        **BET_SETTING_DEFAULTS,
        **(
            _read_bet(_default_setting_node(defaults_node, "bet"))
            if isinstance(defaults_node, (ast.Dict, ast.Call))
            else {}
        ),
    }
    streamers_readable = _streamers_readable(tree) and _settings_names_trusted(
        tree, _assignment(tree, "STREAMERS"), ("STREAMERS",)
    )
    _forget_unknown(
        effective_streamer_defaults, inherited_unknown, STREAMER_SETTING_DEFAULTS
    )
    logger_settings = miner.get("logger_settings") or {}
    update_interval = miner.get("update_check_interval_hours", 24)
    startup_only = update_interval == "inf" or (
        isinstance(update_interval, dict)
        and update_interval.get("__call__") == "float"
        and update_interval.get("__args__") == ["inf"]
    )

    streamers: list[ManagedStreamer] = []
    for node in streamer_nodes.elts:
        username = _streamer_value(node)
        if username is None:
            continue
        # Streamer() strips the username, so the dashboard shows it stripped.
        username = username.strip()
        settings = dict(effective_streamer_defaults)
        parsed = _simple_value(node) if isinstance(node, ast.Call) else {}
        explicit_settings = parsed.get("settings")
        if explicit_settings is None and len(parsed.get("__args__", [])) > 1:
            explicit_settings = parsed["__args__"][1]
        if not isinstance(explicit_settings, dict):
            # A variable or other expression (e.g. Streamer("x", SETTINGS)):
            # the dashboard can't read it, and edits to it are refused.
            explicit_settings = {}
        settings.update(
            {
                name: explicit_settings[name]
                for name in STREAMER_SETTING_NAMES - {"bet"}
                if name in explicit_settings and explicit_settings[name] is not None
            }
        )
        settings["bet"] = {
            **effective_streamer_defaults["bet"],
            **_read_bet(_streamer_bet_node(node)),
        }
        if streamers_readable:
            unknown, locked = _streamer_access(node, inherited_unknown)
            inherited = _inherited_bet_keys(node)
        else:
            unknown = locked = _setting_keys()
            inherited = set()
        _forget_unknown(settings, unknown, effective_streamer_defaults)
        streamers.append(
            {
                "username": username,
                "settings": settings,
                # Settings whose value the dashboard can't read (shown as
                # unknown) and those it can't change (refused on save).
                "unknown": sorted(unknown),
                "locked": sorted(locked),
                # The bet fields its entry leaves to streamer_settings.
                "inherited": sorted(inherited),
            }
        )

    categories = [
        node.value
        for node in category_nodes.elts
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    miner_node = _assignment(tree, "MINER_CONFIG")
    priority_node = _dict_item(miner_node, "streamer_source_priority")
    mine_node = _assignment(tree, "MINE_CONFIG")
    # The checks the dashboard's save makes, which writes the priority and
    # every key in SOURCE_FLAG_KEYS: when they refuse, the switches may not
    # show what the miner uses either (a ** mapping can set any of them).
    try:
        for node, name in ((miner_node, "MINER_CONFIG"), (mine_node, "MINE_CONFIG")):
            if not isinstance(node, ast.Dict):
                raise ConfigEditError(f"{name} must be a literal dictionary.")
        _require_config_dicts_unchanged(tree)
        _require_dict_edit_allowed(
            miner_node, "MINER_CONFIG", "streamer_source_priority"
        )
        _require_readable_source_priority(priority_node)
        prerequisites = [key for key, _, _ in SOURCE_PREREQUISITES.values()]
        for key in (*SOURCE_FLAG_KEYS, *prerequisites):
            _require_dict_edit_allowed(mine_node, "MINE_CONFIG", key)
            if _source_flag_unreadable(mine_node, key) and not (
                # None, like a missing key, leaves it to the list.
                key == FOLLOWERS_WATCH_STREAK_KEY
                and _followers_watch_streak_unset(mine_node)
            ):
                raise ConfigEditError(f"MINE_CONFIG[{key!r}] isn't True or False.")
        sources_editable = True
    except ConfigEditError:
        sources_editable = False
    # The checks a save that sends the Wildcard quests checkbox makes for it.
    try:
        if sources_editable:
            _require_source_flag_editable(mine_node, WILDCARD_QUESTS_KEY)
        wildcard_quests_editable = sources_editable
    except ConfigEditError:
        wildcard_quests_editable = False
    locked_sources = _locked_sources(mine_node)
    # The miner runs each source on its own setting, listed or not, and only
    # when it is True itself (a missing one has its default).
    sources = {
        name: _source_flag_true(mine_node, key, default) and name not in locked_sources
        for name, (key, default) in SOURCE_SWITCHES.items()
    }
    source_order = _source_order(priority_node)
    notifications: dict[NotificationProvider, ManagedNotification] = {}
    for provider, schema in NOTIFICATION_SCHEMAS.items():
        configured = logger_settings.get(provider)
        if not isinstance(configured, dict):
            configured = {}
        else:
            configured = dict(configured)
            for name, value in zip(
                NOTIFICATION_POSITIONAL_FIELDS[provider],
                configured.get("__args__", []),
            ):
                configured.setdefault(name, value)
        fields = {
            name: configured.get(name)
            for name in schema["fields"]
            if name in configured
        }
        for name, default in NOTIFICATION_FIELD_DEFAULTS.get(provider, {}).items():
            fields.setdefault(name, default)
        secrets = {name: bool(configured.get(name)) for name in schema["secrets"]}
        available = {
            name for name, value in fields.items() if value not in (None, "", [])
        }
        available.update(name for name, present in secrets.items() if present)
        notifications[provider] = {
            "enabled": bool(configured),
            "fields": fields,
            "secrets": secrets,
            "test_available": bool(configured)
            and NOTIFICATION_REQUIRED[provider].issubset(available),
        }

    return {
        "streamers": streamers,
        "streamer_defaults": effective_streamer_defaults,
        "streamer_defaults_unknown": sorted(inherited_unknown),
        "categories": categories,
        "category": {
            "limit": mine.get("category_limit", 30),
            "sort": mine.get("category_sort", "VIEWERS_DESC"),
            "refresh_interval_hours": mine.get("category_refresh_interval_hours", 6),
            "drops_enabled": mine.get("category_drops_enabled", True),
        },
        "sources": sources,
        "source_order": source_order,
        "sources_editable": sources_editable,
        # Switches that can't be turned on until config.py changes.
        "locked_sources": locked_sources,
        "followers_without_watch_streaks": sources["followers"]
        and _followers_watch_streaks_off(priority_node, mine_node),
        "category_drops_override_streamers": _source_flag_true(
            mine_node, "category_drops_override_streamers"
        ),
        "wildcard_quests": _source_flag_true(mine_node, WILDCARD_QUESTS_KEY),
        # False shows the checkbox read-only while the other switches can
        # still be saved (see WILDCARD_QUESTS_KEY).
        "wildcard_quests_editable": wildcard_quests_editable,
        "logging": {
            "console_level": logger_settings.get("console_level", "INFO"),
            "file_level": logger_settings.get("file_level", "DEBUG"),
            "daily_report": logger_settings.get("daily_report", False),
            "daily_report_time": logger_settings.get("daily_report_time", "00:00"),
        },
        "updates": {
            "enabled": miner.get("update_check", True),
            "interval_hours": 24 if startup_only else update_interval,
            "startup_only": startup_only,
        },
        "login": {"android": miner.get("android_login", False) is True},
        "history": _history_settings(analytics_node),
        "notifications": notifications,
        "notification_schemas": NOTIFICATION_SCHEMAS,
        # WATCH_STATUS is never sent to notifiers, so it isn't offered.
        "notification_event_options": [
            event.name for event in Events if event is not Events.WATCH_STATUS
        ],
    }


_UNREADABLE = object()


def _analytics_literal(analytics_node, key):
    """The ANALYTICS_CONFIG value the miner runs with, as a literal: None
    when the key is missing (or ANALYTICS_CONFIG is None), _UNREADABLE when
    the dashboard can't evaluate it (ANALYTICS_CONFIG or the value is a
    variable or a call, or a later ``**`` entry or computed key may set
    the key)."""

    if analytics_node is None or (
        isinstance(analytics_node, ast.Constant) and analytics_node.value is None
    ):
        return None
    if not isinstance(analytics_node, ast.Dict):
        return _UNREADABLE
    node = None
    for item_key, value in zip(analytics_node.keys, analytics_node.values):
        if item_key is None or not isinstance(item_key, ast.Constant):
            # ``**mapping`` or a computed key: it may set the key,
            # overriding what came before.
            node = _UNREADABLE
        elif item_key.value == key:
            # The last entry wins, as in Python (and the editor writes it).
            node = value
    if node is None:
        return None
    if node is _UNREADABLE:
        return _UNREADABLE
    try:
        # Not None or _UNREADABLE (returned above): a value node.
        return ast.literal_eval(cast(ast.expr, node))
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return _UNREADABLE


def _history_retention_value(value):
    """The retention History runs with for a configured value, read the way
    ``history._history_retention_days`` reads it."""

    days = None if value is None else parse_retention_days(value)
    return HISTORY_RETENTION_DEFAULT if days is None else days


def _history_settings(analytics_node):
    """History's settings as the miner reads them.  A value the dashboard
    can't evaluate is None: the form leaves it alone unless changed."""

    retention = _analytics_literal(analytics_node, "history_retention_days")
    retention = (
        None if retention is _UNREADABLE else _history_retention_value(retention)
    )
    import_analytics = _analytics_literal(analytics_node, "history_import_analytics")
    import_analytics = (
        None if import_analytics is _UNREADABLE else import_analytics is not False
    )
    override, ignored = _history_retention_override()
    return {
        "retention_days": retention,
        "import_analytics": import_analytics,
        # A valid environment value wins over the saved one.
        "retention_env_override": override,
        # Set but invalid: History ignores it (and logs a warning).
        "retention_env_ignored": ignored,
        # The most the form saves; a larger configured value is shown in a
        # note instead of in the box.
        "retention_max_days": HISTORY_RETENTION_MAX_DAYS,
    }


def _history_retention_override():
    """``(days, ignored)`` for TCPM_HISTORY_RETENTION_DAYS, read the way
    ``history._history_retention_days`` reads it: days is None unless it is
    a whole number of days, 0 or more; ignored is True when it is set to
    anything else."""

    raw = os.environ.get(HISTORY_RETENTION_ENV_VAR)
    if raw in (None, ""):
        return None, False
    days = parse_retention_days(raw)
    return days, days is None


def _overrides_path(config_path):
    return Path(config_path).with_name(WEB_CONFIG_FILENAME)


def load_web_overrides(config_path: str | os.PathLike[str]) -> dict[str, Any]:
    """The legacy web-config.json as read: any JSON object, expected to
    follow config_types.WebOverrides. migrate_web_config validates it."""
    path = _overrides_path(config_path)
    if not path.is_file():
        return {}
    try:
        source = path.read_text(encoding="utf-8")
    except OSError:
        raise
    try:
        data = json.loads(source)
    except json.JSONDecodeError as error:
        raise ConfigEditError(
            f"{WEB_CONFIG_FILENAME} contains invalid JSON."
        ) from error
    if not isinstance(data, dict):
        raise ConfigEditError(f"{WEB_CONFIG_FILENAME} must contain a JSON object.")
    return data


# Under the mutex, so a read made while a Config tab action is being written
# (the dashboard reloads after a request it gave up on) sees the finished
# write, never the file half-way through it.
@_holding_config_mutex
def read_managed_web_config(config_path: str | os.PathLike[str]) -> ManagedWebConfig:
    return _base_web_config(config_path)


@_holding_config_mutex
def migrate_web_config(config_path: str | os.PathLike[str]) -> bool:
    path = _overrides_path(config_path)
    if not path.is_file():
        return False
    # Move everything into config.py in one write before retiring the file,
    # so a refusal part-way leaves both files as they were.
    with _config_edit(config_path):
        overrides = load_web_overrides(config_path)
        if "streamers" in overrides:
            records = overrides["streamers"]
            if not isinstance(records, list):
                raise ConfigEditError("Managed streamers must be a list.")
            for record in records:
                if not isinstance(record, dict):
                    raise ConfigEditError("Each managed streamer must be an object.")
                username = record.get("username")
                if (
                    not isinstance(username, str)
                    or STREAMER_RE.fullmatch(username) is None
                ):
                    raise ConfigEditError(
                        "Each managed streamer needs a valid username."
                    )
                _validate_streamer_settings(record.get("settings", {}))
            try:
                always_write = {}
                for record in records:
                    key = _username_key(record["username"])
                    # _write_streamers uses the first record for each username.
                    if key not in always_write:
                        always_write[key] = _require_editable_settings(
                            config_path, key, record.get("settings") or {}
                        )
                _write_streamers(
                    config_path,
                    records,
                    {
                        _username_key(str(record.get("username", "")))
                        for record in records
                    },
                    always_write=always_write,
                )
            except ConfigEditError as error:
                raise ConfigEditError(
                    f"Couldn't move the streamers saved in {path.name} into "
                    f"config.py. {error} To discard them instead, delete "
                    f"{path.name}."
                ) from error
        if "categories" in overrides:
            categories = overrides["categories"]
            if not isinstance(categories, list) or any(
                not _valid_managed_category(category) for category in categories
            ):
                raise ConfigEditError(
                    "Managed categories must be a list of valid values."
                )
            _write_config_categories(config_path, categories)
        actions = {
            "category": "update_category",
            "sources": "update_sources",
            "logging": "update_logging",
            "updates": "update_updates",
        }
        for name, action in actions.items():
            if name in overrides:
                if not isinstance(overrides[name], dict):
                    messages = {
                        "category": "Invalid managed category settings.",
                        "sources": "Managed stream sources must be Boolean values.",
                        "logging": "Invalid managed logging settings.",
                        "updates": "Invalid managed update settings.",
                    }
                    raise ConfigEditError(messages[name])
                _update_managed_web_config(
                    config_path,
                    {"action": action, "values": overrides[name]},
                    migrating=True,
                )
        notifications = overrides.get("notifications", {})
        if not isinstance(notifications, dict):
            raise ConfigEditError("Managed notifications must be an object.")
        for provider, update in notifications.items():
            if provider not in NOTIFICATION_SCHEMAS or not isinstance(update, dict):
                raise ConfigEditError("Invalid managed notification provider.")
            if not isinstance(update.get("fields", {}), dict) or not isinstance(
                update.get("secrets", {}), dict
            ):
                raise ConfigEditError(
                    "Managed notification fields and secrets must be objects."
                )
            values = dict(update.get("fields", {}))
            values.update(
                {
                    name: value
                    for name, value in update.get("secrets", {}).items()
                    # provider is a key of NOTIFICATION_SCHEMAS (checked above).
                    if name
                    in cast(
                        NotificationSchema, NOTIFICATION_SCHEMAS.get(provider, {})
                    ).get("secrets", ())
                }
            )
            if "enabled" in update:
                values["enabled"] = update["enabled"]
            _update_managed_web_config(
                config_path,
                {
                    "action": "update_notification",
                    "provider": provider,
                    "values": values,
                },
            )
    os.replace(path, path.with_name(f".{WEB_CONFIG_FILENAME}.migrated.bak"))
    return True


def _write_web_overrides(config_path, data):
    path = _overrides_path(config_path)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent), text=True
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
            json.dump(data, temporary, indent=2, sort_keys=True)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            os.chmod(temporary_name, 0o600)
        except OSError:
            # Some mounted and Windows filesystems do not expose POSIX modes.
            pass
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _write_config_categories(config_path, categories):
    path = Path(config_path)
    encoded = _read_config_bytes(path)
    tree, _streamers, category_node = _config_lists(encoded.decode("utf-8-sig"))
    _require_dict_edit_allowed(
        _assignment(tree, "MINE_CONFIG"), "MINE_CONFIG", "categories"
    )
    if not all(
        isinstance(item, ast.Constant) and isinstance(item.value, str)
        for item in category_node.elts
    ):
        # The list is rewritten from the names the dashboard reads, so a
        # variable or *unpacking in it would be dropped.
        raise ConfigEditError(
            "MINE_CONFIG['categories'] in config.py has entries that aren't "
            "plain strings, so the dashboard can't change the list without "
            "losing them. Edit the categories in config.py instead."
        )
    encoded_lines = encoded.splitlines(keepends=True)
    start = _byte_offset(encoded_lines, category_node.lineno, category_node.col_offset)
    end = _byte_offset(
        encoded_lines, category_node.end_lineno, category_node.end_col_offset
    )
    line = _line_text(encoded_lines, category_node.lineno)
    indentation = line[: len(line) - len(line.lstrip())]
    if categories:
        newline = _newline(encoded)
        rendered = (
            "["
            + newline
            + "".join(
                f"{indentation}    {category!r},{newline}" for category in categories
            )
            + f"{indentation}]"
        )
    else:
        rendered = "[]"
    updated = encoded[:start] + rendered.encode("utf-8") + encoded[end:]
    _require_parses(updated)
    _store_config_bytes(path, updated)


def _replace_config_node(config_path, node, rendered):
    path = Path(config_path)
    # Read bytes, not text: read_text() translates CRLF to LF, which would
    # rewrite every line ending in the user's file.
    encoded = _read_config_bytes(path)
    # Split bytes, not str: str.splitlines() also breaks on U+2028, a form
    # feed and similar characters, which would shift the offsets and splice
    # the value into the wrong place.
    encoded_lines = encoded.splitlines(keepends=True)
    start = _byte_offset(encoded_lines, node.lineno, node.col_offset)
    end = _byte_offset(encoded_lines, node.end_lineno, node.end_col_offset)
    updated = encoded[:start] + rendered.encode("utf-8") + encoded[end:]
    _require_parses(updated)
    _store_config_bytes(path, updated)


def _staged_key(config_path):
    return os.path.abspath(os.fspath(config_path))


def _read_config_bytes(config_path):
    """config.py as this thread's open edit has it, or as it is on disk."""
    staged = getattr(_STAGED_CONFIG, "files", None)
    if staged is not None:
        key = _staged_key(config_path)
        if key in staged:
            return staged[key]
    return Path(config_path).read_bytes()


def _read_config_source(config_path):
    # Python's parser reads \r\n and \r line breaks itself, so the text
    # doesn't need read_text()'s newline translation. utf-8-sig drops a BOM,
    # which Python skips when it runs config.py but ast.parse(str) rejects.
    return _read_config_bytes(config_path).decode("utf-8-sig")


def _store_config_bytes(path, updated):
    """Write config.py, or keep the bytes for the open edit to write later."""
    staged = getattr(_STAGED_CONFIG, "files", None)
    key = _staged_key(path)
    if staged is not None and key in staged:
        staged[key] = updated
        return
    path = Path(path)
    _require_walrus_bindings_kept(path.read_bytes(), updated)
    _replace_config_bytes(path, updated, stat.S_IMODE(path.stat().st_mode))


@contextlib.contextmanager
def _config_edit(config_path):
    """Write all of an edit's changes to config.py at once, or none of them.

    A dashboard action can change several parts of config.py, for example
    MINER_CONFIG and then MINE_CONFIG. Writing each part as it goes would
    leave the first change saved when a later part is refused, while the
    dashboard reports the whole action as failed. Inside this block every
    read sees the changes made so far and every write is kept in memory; the
    result is written once when the block finishes without an error. A block
    opened inside another one for the same file joins it.
    """
    key = _staged_key(config_path)
    outer = getattr(_STAGED_CONFIG, "files", None)
    if outer is not None and key in outer:
        yield
        return
    path = Path(config_path)
    original = path.read_bytes()
    _STAGED_CONFIG.files = {**(outer or {}), key: original}
    try:
        yield
        updated = _STAGED_CONFIG.files[key]
    finally:
        _STAGED_CONFIG.files = outer
    if updated != original:
        _require_walrus_bindings_kept(original, updated)
        _replace_config_bytes(path, updated, stat.S_IMODE(path.stat().st_mode))


def _walrus_targets(encoded):
    # Counted, not a set: another (name := ...) elsewhere, such as in a
    # function, doesn't make up for the one an edit removed.
    return collections.Counter(
        node.target.id
        for node in ast.walk(ast.parse(encoded))
        if isinstance(node, ast.NamedExpr)
    )


def _require_walrus_bindings_kept(original, updated):
    """Refuse an edit that replaced or removed a (name := ...) expression.

    Other code in config.py may use the name it binds, so dropping it could
    leave config.py raising NameError when it runs.
    """
    lost = _walrus_targets(original) - _walrus_targets(updated)
    if lost:
        names = ", ".join(sorted(lost))
        raise ConfigEditError(
            f"This change would replace the expression that assigns {names} "
            "with :=, which other settings in config.py may use. Make this "
            "change in config.py instead."
        )


def _replace_config_bytes(path, updated, mode):
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent), text=False
    )
    try:
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(updated)
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            os.chmod(temporary_name, mode)
        except OSError:
            pass
        try:
            os.replace(temporary_name, path)
        except OSError as error:
            if error.errno != errno.EBUSY:
                raise
            with path.open("r+b") as handle:
                handle.seek(0)
                handle.write(updated)
                handle.truncate()
                handle.flush()
                os.fsync(handle.fileno())
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _expression(source):
    return ast.parse(source, mode="eval").body


def _unpacked_dict_keys(node):
    """The keys a ``**`` entry is known to set, or None when they can't be read."""
    if not isinstance(node, ast.Dict):
        return None
    keys = set()
    for key in node.keys:
        if key is None or not (
            isinstance(key, ast.Constant) and isinstance(key.value, str)
        ):
            return None
        keys.add(key.value)
    return keys


def _require_dict_edit_allowed(dictionary, assignment_name, name):
    """Refuse a dict edit unless the miner uses the literal entry it changes.

    Python applies each entry in order, so a later ``**`` mapping or computed
    key replaces an earlier literal entry. The dashboard could then report the
    saved value while the miner keeps using another one. The edit is allowed
    only when the last literal entry for name comes after every entry that
    might set it, or when nothing else can set it and the edit adds the entry
    at the end. An entry that might set it is a ``**`` mapping whose keys
    can't all be read or that names it, or a key that isn't a constant.
    """
    index = next(
        (
            position
            for position in reversed(range(len(dictionary.keys)))
            if isinstance(dictionary.keys[position], ast.Constant)
            and dictionary.keys[position].value == name
        ),
        None,
    )
    for position, key in enumerate(dictionary.keys):
        if index is not None and position < index:
            # The literal entry after this one wins.
            continue
        if isinstance(key, ast.Constant):
            continue
        if key is not None:
            raise ConfigEditError(
                f"{assignment_name} in config.py has a key that isn't a plain "
                "string, so the dashboard can't tell whether it sets "
                f"{name!r}. Edit {name!r} in config.py instead."
            )
        unpacked = _unpacked_dict_keys(dictionary.values[position])
        if unpacked is None:
            raise ConfigEditError(
                f"{assignment_name} in config.py unpacks a mapping whose keys "
                "cannot be read, so the dashboard cannot edit it reliably. "
                f"Edit {name!r} in config.py instead."
            )
        if name in unpacked:
            if index is None:
                raise ConfigEditError(
                    f"{assignment_name} in config.py sets {name!r} by "
                    "unpacking a mapping, so the dashboard cannot edit it "
                    f"reliably. Edit {name!r} in config.py instead."
                )
            raise ConfigEditError(
                f"{assignment_name} in config.py unpacks a mapping after "
                f"{name!r} that would override it. Edit {name!r} in "
                "config.py instead."
            )


def _require_call_keywords_editable(call, names, label):
    """Refuse keyword edits that * or ** arguments of the call may conflict with.

    A keyword also passed through ``**`` makes the call raise TypeError when
    config.py runs, and arguments the dashboard can't read may supply any
    keyword, so it can't show or change them reliably.
    """
    if any(isinstance(argument, ast.Starred) for argument in call.args):
        raise ConfigEditError(
            f"{label} in config.py uses * arguments, so the dashboard cannot "
            "edit it reliably. Edit it in config.py instead."
        )
    for keyword in call.keywords:
        if keyword.arg is not None:
            continue
        unpacked = _unpacked_dict_keys(keyword.value)
        conflicts = sorted(names if unpacked is None else set(names) & unpacked)
        if conflicts:
            raise ConfigEditError(
                f"{label} in config.py passes ** arguments that may set "
                f"{', '.join(map(repr, conflicts))}, so the dashboard cannot "
                "edit it reliably. Edit it in config.py instead."
            )


def _require_logger_settings_editable(config_path, names=()):
    """Refuse a LoggerSettings edit the miner wouldn't see as saved.

    MINER_CONFIG's logger_settings entry must be the one the miner uses, and
    the LoggerSettings(...) call must not take names through * or **.
    """
    tree = ast.parse(_read_config_source(config_path))
    dictionary = _assignment(tree, "MINER_CONFIG")
    if not isinstance(dictionary, ast.Dict):
        raise ConfigEditError("MINER_CONFIG must be a literal dictionary.")
    _require_dict_edit_allowed(dictionary, "MINER_CONFIG", "logger_settings")
    logger_settings = _dict_item(dictionary, "logger_settings")
    if isinstance(logger_settings, ast.Call) and not _is_constructor_call(
        logger_settings, "LoggerSettings", tree, "TwitchChannelPointsMiner.logger"
    ):
        # A helper such as make_logger() doesn't take LoggerSettings'
        # arguments, so adding one would raise TypeError when config.py runs.
        raise ConfigEditError(
            "MINER_CONFIG['logger_settings'] in config.py isn't written as "
            "LoggerSettings(...), so the dashboard can't change it. Edit it "
            "in config.py instead."
        )
    if isinstance(logger_settings, ast.Call) and names:
        _require_call_keywords_editable(
            logger_settings, names, "MINER_CONFIG['logger_settings']"
        )


def _set_dict_items(config_path, assignment_name, values):
    if not values:
        return
    # Check every value before writing any of them, so a refusal leaves
    # config.py exactly as it was.
    dictionary = _assignment(
        ast.parse(_read_config_source(config_path)), assignment_name
    )
    if not isinstance(dictionary, ast.Dict):
        raise ConfigEditError(f"{assignment_name} must be a literal dictionary.")
    for name in values:
        _require_dict_edit_allowed(dictionary, assignment_name, name)
    for name, rendered in values.items():
        source = _read_config_source(config_path)
        dictionary = _assignment(ast.parse(source), assignment_name)
        existing = {
            key.value: index
            for index, key in enumerate(dictionary.keys)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        if name in existing:
            _replace_config_node(
                config_path, dictionary.values[existing[name]], rendered
            )
        else:
            _insert_config_item(config_path, dictionary, f"{name!r}: {rendered}")


def _bom_length(encoded_lines, lineno):
    """Bytes of a UTF-8 BOM before ast's column 0 on this line.

    Python skips a BOM at the start of the file, and ast doesn't count it
    in the first line's columns.
    """
    if lineno == 1 and encoded_lines and encoded_lines[0].startswith(codecs.BOM_UTF8):
        return len(codecs.BOM_UTF8)
    return 0


def _byte_offset(encoded_lines, lineno, col_offset):
    # ast columns are UTF-8 byte offsets, and bytes.splitlines() breaks lines
    # exactly where the tokenizer does (unlike str.splitlines()).
    return (
        sum(len(line) for line in encoded_lines[: lineno - 1])
        + _bom_length(encoded_lines, lineno)
        + col_offset
    )


def _line_text(encoded_lines, lineno):
    """The text of a line as ast sees it (without the file's BOM)."""
    line = encoded_lines[lineno - 1]
    return line[_bom_length(encoded_lines, lineno) :].decode("utf-8")


def _container_children(container):
    if isinstance(container, ast.Dict):
        return [node for node in container.values if node is not None]
    if isinstance(container, ast.Call):
        return [*container.args, *container.keywords]
    return list(getattr(container, "elts", []))


def _scan_item_tail(segment):
    """Scan the bytes between a container's last element and its closer.

    Only redundant closing parentheses of that element (ast positions exclude
    them), a separating comma, whitespace and comments can appear there.
    Returns (offset just past the element's own parentheses, has_comma).
    """
    item_end = 0
    has_comma = False
    index = 0
    while index < len(segment):
        char = segment[index : index + 1]
        if char == b"#":
            newline = _line_break_at(segment, index)
            index = len(segment) if newline == -1 else newline
            continue
        if char == b",":
            has_comma = True
        elif char == b")" and not has_comma:
            item_end = index + 1
        index += 1
    return item_end, has_comma


def _insert_config_item(config_path, container, rendered):
    path = Path(config_path)
    # Read bytes, so the inserted line uses the file's own line endings.
    encoded = _read_config_bytes(path)
    updated = _insert_item_bytes(encoded, container, rendered)
    _require_parses(updated)
    _store_config_bytes(path, updated)


def _require_parses(encoded):
    try:
        # compile, not ast.parse: only the compiler rejects some errors, such
        # as a __future__ import that no longer comes first.
        compile(encoded, "config.py", "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as error:
        raise ConfigEditError(
            f"Refusing to save a configuration that would not parse: {error}"
        ) from error


def _insert_item_bytes(encoded, container, rendered, inline=False):
    """Return encoded with rendered appended to container's items.

    The item goes on its own line. With inline=True, a container written on
    a single line keeps that layout and gets the item inline instead.
    """
    encoded_lines = encoded.splitlines(keepends=True)
    closing = (
        _byte_offset(encoded_lines, container.end_lineno, container.end_col_offset) - 1
    )
    children = _container_children(container)
    comma_at = None
    if children:
        last = max(children, key=lambda node: (node.end_lineno, node.end_col_offset))
        last_end = _byte_offset(encoded_lines, last.end_lineno, last.end_col_offset)
        item_end, has_comma = _scan_item_tail(encoded[last_end:closing])
        if not has_comma:
            comma_at = last_end + item_end
    if inline and container.lineno == container.end_lineno:
        separator = b"" if not children else b" " if comma_at is None else b", "
        if comma_at is not None:
            # Insert right after the last item (and its own parentheses).
            closing = comma_at
        return (
            encoded[:closing] + separator + rendered.encode("utf-8") + encoded[closing:]
        )
    # bytes.splitlines() breaks only on CR and LF, so the line number lines up
    # with ast's even when the file has form feeds or U+2028 in it.
    container_line = _line_text(encoded_lines, container.lineno)
    base_indent = container_line[: len(container_line) - len(container_line.lstrip())]
    indentation = base_indent + "    "
    newline = _newline(encoded)
    line_start = len(encoded[:closing].rstrip(b" \t"))
    if encoded[:line_start].endswith((b"\n", b"\r")):
        # The closing bracket has its own line: add the item above it.
        closing = line_start
        insertion = f"{indentation}{rendered},{newline}".encode("utf-8")
    else:
        insertion = f"{newline}{indentation}{rendered},{newline}{base_indent}".encode(
            "utf-8"
        )
    updated = encoded[:closing] + insertion + encoded[closing:]
    if comma_at is not None:
        updated = updated[:comma_at] + b"," + updated[comma_at:]
    return updated


def _newline(encoded):
    """The line break config.py uses, so edits don't mix CRLF, CR and LF."""
    if b"\r\n" in encoded:
        return "\r\n"
    if b"\r" in encoded and b"\n" not in encoded:
        return "\r"
    return "\n"


def _call_keyword(call, name):
    return next((item for item in call.keywords if item.arg == name), None)


def _set_call_keywords(call, values):
    for name, rendered in values.items():
        keyword = _call_keyword(call, name)
        if rendered is None:
            if keyword is not None:
                call.keywords.remove(keyword)
            continue
        value = _expression(rendered)
        if keyword is None:
            call.keywords.append(ast.keyword(arg=name, value=value))
        else:
            keyword.value = value


def _logger_settings_positional_fields():
    """LoggerSettings' parameters in the order it takes them positionally."""
    import inspect

    from TwitchChannelPointsMiner.logger import LoggerSettings

    return tuple(inspect.signature(LoggerSettings.__init__).parameters)[1:]


def _write_call_keywords(
    config_path, find_call, values, label="A constructor call", positional=()
):
    """Set keyword arguments of a call in config.py.

    positional names the call's parameters in order. A value already passed
    positionally is replaced where it is: adding it as a keyword too would
    make the call raise TypeError when config.py runs.
    """
    if not values:
        return
    call = find_call(ast.parse(_read_config_source(config_path)))
    if not isinstance(call, ast.Call):
        raise ConfigEditError("Expected a constructor call in config.py.")
    _require_call_keywords_editable(call, set(values), label)
    for name, rendered in values.items():
        source = _read_config_source(config_path)
        call = find_call(ast.parse(source))
        keyword = _call_keyword(call, name)
        given_positionally = tuple(positional)[: len(call.args)]
        if keyword is not None:
            _replace_config_node(config_path, keyword.value, rendered)
        elif name in given_positionally:
            _replace_config_node(
                config_path, call.args[given_positionally.index(name)], rendered
            )
        else:
            _insert_config_item(config_path, call, f"{name}={rendered}")


def _write_streamers(
    config_path, records, updated_usernames=None, always_write=None, pin_bet=None
):
    # pin_bet maps a username to the bet fields the user submitted for it:
    # one its entry leaves to streamer_settings is written even when it
    # equals the inherited value, since the user chose it for this streamer.
    if isinstance(updated_usernames, str):
        updated_usernames = {_username_key(updated_usernames)}
    else:
        updated_usernames = {
            _username_key(username) for username in updated_usernames or ()
        }
    # Write only the settings that differ from what the streamer has now, so
    # values it inherits from the global defaults stay inherited (but see
    # pin_bet).
    path = Path(config_path)
    # Read bytes, so CRLF line breaks are kept.
    original = _read_config_bytes(path)
    # The miner uses only one entry for a duplicated username, so edits to
    # it can't be applied reliably.
    keys = [
        key
        for key in map(_streamer_key, _streamers_list(original).elts)
        if key is not None
    ]
    duplicate = next((key for key in keys if keys.count(key) > 1), None)
    if duplicate is not None:
        raise ConfigEditError(
            f"{duplicate} is listed more than once in STREAMERS in config.py. "
            "Remove the extra entry in config.py, then try again."
        )
    names = [_username_key(record["username"]) for record in records]
    duplicate = next((name for name in names if names.count(name) > 1), None)
    if duplicate is not None:
        raise ConfigEditError(f"{duplicate} can be listed only once.")
    base = _base_web_config(config_path)
    # With a duplicated username, the first entry is the one that is edited.
    current: dict[str, dict[str, Any]] = {}
    for item in base["streamers"]:
        current.setdefault(_username_key(item["username"]), item["settings"])
    # always_write maps a username to settings whose current value can't be
    # read, so they're written even when they look unchanged.
    always_write = always_write or {}
    nodes: dict[str | None, ast.expr] = {}
    for node in _streamers_list(original).elts:
        nodes.setdefault(_streamer_key(node), node)
    settings_changes = {}
    seen = set()
    for record in records:
        key = _username_key(record["username"])
        if key not in updated_usernames or key in seen:
            continue
        seen.add(key)
        effective = current.get(key, base["streamer_defaults"])
        forced = always_write.get(key, ())
        pinned = (pin_bet or {}).get(key, ())
        # None hands a bet field back to streamer_settings: only a value the
        # entry sets itself has anything to remove.
        own_bet = _own_bet_fields(nodes[key]) if key in nodes else set()
        changed = {}
        for name, value in (record.get("settings") or {}).items():
            if name == "bet":
                effective_bet = effective.get("bet") or {}
                bet_changes: dict[str, Any] = {}
                for field, field_value in (value or {}).items():
                    if field_value is None and field in BET_INHERITABLE_FIELDS:
                        if field in (own_bet or ()):
                            bet_changes[field] = None
                    elif (
                        not _same_setting(effective_bet.get(field), field_value)
                        or f"bet.{field}" in forced
                        or (
                            field in pinned
                            and own_bet is not None
                            and field in BET_INHERITABLE_FIELDS - own_bet
                        )
                    ):
                        bet_changes[field] = field_value
                if bet_changes:
                    changed["bet"] = bet_changes
            elif not _same_setting(effective.get(name), value) or name in forced:
                changed[name] = value
        if changed:
            settings_changes[key] = changed
    encoded = original
    wanted = [record["username"] for record in records]
    wanted_keys = [_username_key(username) for username in wanted]

    # Edit STREAMERS in place instead of regenerating it, so comments,
    # formatting and entries the dashboard doesn't understand survive.
    # Remove entries that are no longer wanted.
    while True:
        streamers = _streamers_list(encoded)
        index = next(
            (
                index
                for index, node in enumerate(streamers.elts)
                if _streamer_key(node) is not None
                and _streamer_key(node) not in wanted_keys
            ),
            None,
        )
        if index is None:
            break
        removed_key = _streamer_key(streamers.elts[index])
        # Only comments on the removed entry's own lines may go.
        try:
            updated, (first, last) = _remove_list_item(encoded, streamers, index)
            ast.parse(updated)
            kept = [
                text for line, text in _comments(encoded) if not first <= line <= last
            ]
            remaining = [text for _line, text in _comments(updated)]
            for text in kept:
                remaining.remove(text)
        except (SyntaxError, ValueError, tokenize.TokenError):
            # e.g. a comma that starts the next entry's line.
            raise ConfigEditError(
                f"{removed_key} can't be removed from the dashboard because of "
                "how its entry is written in config.py. Remove it in config.py "
                "instead."
            ) from None
        encoded = updated

    # Append new entries as plain usernames.
    present = {_streamer_key(node) for node in _streamers_list(encoded).elts}
    for username in wanted:
        if _username_key(username) not in present:
            # STREAMER_RE limits usernames to [A-Za-z0-9_], so this is a
            # valid literal in the double quotes Black and the example use.
            encoded = _insert_item_bytes(
                encoded, _streamers_list(encoded), f'"{username}"', inline=True
            )
            present.add(_username_key(username))

    # Reorder by moving each entry's source text into its new slot.
    streamers = _streamers_list(encoded)
    slots = [
        index
        for index, node in enumerate(streamers.elts)
        if _streamer_key(node) is not None
    ]
    # Duplicate usernames each keep their own entry: the first wanted
    # occurrence takes the first remaining slot with that name.
    slots_by_key: dict[str, list[int]] = {}
    for index in slots:
        slots_by_key.setdefault(_streamer_key(streamers.elts[index]), []).append(index)
    desired = [slots_by_key[key].pop(0) for key in wanted_keys if slots_by_key.get(key)]
    if len(desired) == len(slots) and desired != slots:
        order = list(range(len(streamers.elts)))
        for slot, source_index in zip(slots, desired):
            order[slot] = source_index
        encoded = _reorder_list_items(encoded, streamers, order)

    bet_names: set[str] = set()
    for key, changed in settings_changes.items():
        encoded = _set_streamer_settings(encoded, key, changed, bet_names)

    # Imports go in last: every edit above can still refuse, and a refused
    # edit must leave config.py untouched.
    if settings_changes:
        if any("chat" in changed for changed in settings_changes.values()):
            encoded = _with_config_import(
                encoded,
                "from TwitchChannelPointsMiner.classes.Chat import ChatPresence",
                ("STREAMERS",),
            )
        if bet_names:
            encoded = _with_bet_import(encoded, bet_names)
        encoded = _with_config_import(
            encoded,
            "from TwitchChannelPointsMiner.classes.entities.Streamer import "
            "Streamer, StreamerSettings",
            ("STREAMERS",),
        )

    if encoded != original:
        _require_parses(encoded)
        _store_config_bytes(path, encoded)


def _same_setting(current, value):
    """Whether a submitted setting equals the current one. True == 1 in
    Python, but streak_only=1 is a one-minute window, not True."""
    return current == value and isinstance(current, bool) == isinstance(value, bool)


def _with_bet_import(encoded, names):
    """Import the Bet names an edit wrote into STREAMERS, in one statement."""
    names = [name for name in BET_IMPORT_NAMES if name in names]
    tree = ast.parse(encoded)
    # Refuse names config.py binds some other way, imported already or not.
    _require_import_unshadowed(
        tree, f"from {BET_IMPORT_MODULE} import {', '.join(names)}", ("STREAMERS",)
    )
    missing = [
        name
        for name in names
        if not _has_config_import(
            tree, f"from {BET_IMPORT_MODULE} import {name}", ("STREAMERS",)
        )
    ]
    if not missing:
        return encoded
    return _with_config_import(
        encoded,
        f"from {BET_IMPORT_MODULE} import {', '.join(missing)}",
        ("STREAMERS",),
    )


def _username_key(username):
    """How Streamer() and the miner compare usernames."""
    return username.strip().lower()


def _streamer_key(node):
    username = _streamer_value(node)
    return _username_key(username) if username is not None else None


def _streamers_list(encoded):
    return _config_lists(encoded.decode("utf-8-sig"))[1]


def _node_span(encoded_lines, node):
    return (
        _byte_offset(encoded_lines, node.lineno, node.col_offset),
        _byte_offset(encoded_lines, node.end_lineno, node.end_col_offset),
    )


_ITEM_LINE_TAIL_RE = re.compile(rb",?")


def _next_comma(encoded, position):
    """The offset of the first comma at or after position outside comments.

    Between an entry and its separating comma there can only be
    parentheses, whitespace and comments, so no string can hide a comma.
    """
    while True:
        char = encoded[position : position + 1]
        if char == b",":
            return position
        if char == b"#":
            position += len(_line_tail(encoded, position))
            continue
        if not char:
            raise ConfigEditError("Expected a comma after the entry in config.py.")
        position += 1


def _redundant_paren_start(encoded, boundary, start, parens):
    """Move start back over an entry's redundant opening parentheses, e.g.
    the "(" of ("name"); ast positions exclude them.

    boundary is where the previous entry, or the list's opening bracket, ends.
    Only whitespace, a comma, comments and these parentheses lie between it
    and start.
    """
    if not parens:
        return start
    openings = []
    index = boundary
    while index < start:
        char = encoded[index : index + 1]
        if char == b"#":
            newline = _line_break_at(encoded, index, start)
            index = start if newline == -1 else newline
            continue
        if char == b"(":
            openings.append(index)
        index += 1
    return openings[-parens] if len(openings) >= parens else start


def _own_lines_span(encoded, start, end, closing, is_last, has_comma):
    """The span to delete for an entry that has its lines to itself.

    That means only indentation before the entry, and after it only its comma,
    whitespace and its own comment. Returns those whole lines, so comments on
    other lines (another entry's own-line comment, or the previous entry's
    trailing comment) are kept. When the list's closing bracket follows the
    last entry on its line, the entry is cut up to the bracket instead.
    Returns None for other layouts. start and end include the entry's
    redundant parentheses.
    """
    line_start = _line_start(encoded, start)
    if encoded[line_start:start].strip(b" \t"):
        return None
    line_end = end + len(_line_tail(encoded, end))
    # line_end is at a line break or the end of the file (see _line_tail),
    # so the pattern matches there.
    line_end += len(cast("re.Match[bytes]", _LINE_BREAK_RE.match(encoded, line_end))[0])
    if closing < line_end:
        if not is_last:
            return None
        cut_end = _next_comma(encoded, end) + 1 if has_comma else end
        return line_start, cut_end
    tail = encoded[end:line_end]
    comment = tail.find(b"#")
    code = tail if comment == -1 else tail[:comment]
    if not _ITEM_LINE_TAIL_RE.fullmatch(re.sub(rb"\s", b"", code)):
        return None
    return line_start, line_end


def _comments(encoded):
    """(line, text) for every comment in encoded."""
    return [(line, text) for line, (_column, text) in _comments_with_columns(encoded)]


def _remove_list_item(encoded, container, index):
    """Return (encoded without the entry, (first, last) line of the entry)."""
    encoded_lines = encoded.splitlines(keepends=True)
    elements = container.elts
    is_last = index + 1 == len(elements)
    start, end = _node_span(encoded_lines, elements[index])
    closing = (
        _byte_offset(encoded_lines, container.end_lineno, container.end_col_offset) - 1
    )
    segment_end = (
        closing if is_last else _node_span(encoded_lines, elements[index + 1])[0]
    )
    item_end, has_comma = _scan_item_tail(encoded[end:segment_end])
    boundary = (
        _node_span(encoded_lines, elements[index - 1])[1]
        if index
        else _byte_offset(encoded_lines, container.lineno, container.col_offset) + 1
    )
    start = _redundant_paren_start(
        encoded,
        boundary,
        start,
        re.sub(rb"#[^\r\n]*", b"", encoded[end : end + item_end]).count(b")"),
    )
    end += item_end
    lines = (_line_number(encoded, start), _line_number(encoded, end))

    own_lines = _own_lines_span(encoded, start, end, closing, is_last, has_comma)
    if own_lines is not None:
        return encoded[: own_lines[0]] + encoded[own_lines[1] :], lines
    if not is_last:
        # The next entry follows on the same line, or this one shares its
        # line with the opening bracket: drop the entry, its comma and the
        # spaces after it, but not the line break or anything after it.
        shares_line = False
        if index > 0:
            # Include the previous entry's redundant closing parentheses.
            previous_end = _node_span(encoded_lines, elements[index - 1])[1]
            previous_item_end, _ = _scan_item_tail(encoded[previous_end:start])
            shares_line = (
                _line_break_at(encoded, previous_end + previous_item_end, start) == -1
            )
        comma = _next_comma(encoded, end)
        if shares_line and b"#" in encoded[end:comma]:
            # A comment of the line shared with another entry comes before
            # this entry's comma, so cutting through the comma would drop it.
            raise ValueError("shared comment before the comma")
        end = comma + 1
        while encoded[end : end + 1] in (b" ", b"\t"):
            end += 1
        if encoded[end : end + 1] == b"#" and not shares_line:
            # This entry's own trailing comment. One on a line it shares with
            # another entry belongs to that line, so it stays.
            end += len(_line_tail(encoded, end))
    elif index > 0:
        # The last entry shares its line with the previous one: drop it from
        # the end of the previous entry, so that entry's comma state is kept.
        previous_end = _node_span(encoded_lines, elements[index - 1])[1]
        previous_item_end, _ = _scan_item_tail(encoded[previous_end:start])
        cut = previous_end + previous_item_end
        if b"#" in encoded[cut:start]:
            # The previous entry's comment sits between it and this entry,
            # e.g. a comma that starts this entry's line: cut from the
            # comma, or from this entry's line when the comment follows it.
            comma = _next_comma(encoded, cut)
            if b"#" in encoded[comma:start]:
                cut = _line_start(encoded, start)
            else:
                cut = comma
                line_start = _line_start(encoded, comma)
                rest = _line_tail(encoded, end)
                if not encoded[line_start:comma].strip() and not rest.strip():
                    # The comma's line held only this entry: drop the line.
                    cut = line_start
                    end += len(rest)
                    # end is at a line break or the end of the file (see
                    # _line_tail), so the pattern matches there.
                    end += len(
                        cast("re.Match[bytes]", _LINE_BREAK_RE.match(encoded, end))[0]
                    )
        start = cut
    elif has_comma:
        end = _next_comma(encoded, end) + 1
    return encoded[:start] + encoded[end:], lines


# A line break as Python reads one: CRLF, a lone CR or LF. Matches the empty
# string at the end of the file, where the last line may have none.
_LINE_BREAK_RE = re.compile(rb"\r\n|\r|\n|$")


def _line_break_at(encoded, start, end=None):
    """Where the first CR or LF in encoded[start:end] is, or -1."""
    match = re.compile(rb"[\r\n]").search(
        encoded, start, len(encoded) if end is None else end
    )
    return -1 if match is None else match.start()


def _line_start(encoded, position):
    """Where the line holding position starts."""
    return max(encoded.rfind(b"\n", 0, position), encoded.rfind(b"\r", 0, position)) + 1


def _line_number(encoded, position):
    """The 1-based line of position, counting CRLF as one line break."""
    return len(re.findall(rb"\r\n|\r|\n", encoded[:position])) + 1


def _line_tail(encoded, end):
    """The rest of the line after end, without its line break."""
    newline = _line_break_at(encoded, end)
    return encoded[end:] if newline == -1 else encoded[end:newline]


def _reorder_list_items(encoded, container, order):
    encoded_lines = encoded.splitlines(keepends=True)
    elements = container.elts
    spans = [_node_span(encoded_lines, node) for node in elements]
    texts = [encoded[start:end] for start, end in spans]
    # When every entry ends its own line, a comment after an entry on that
    # line describes the entry, so it moves with it. Between an entry and
    # the line end there can only be parentheses, a comma, spaces and a
    # comment, so the first "#" starts the comment.
    own_lines = all(
        index + 1 == len(elements)
        or elements[index + 1].lineno > elements[index].end_lineno
        for index in range(len(elements))
    )
    closing = (
        _byte_offset(encoded_lines, container.end_lineno, container.end_col_offset) - 1
    )
    # Stop at the list's closing bracket: code after it on the same line
    # isn't part of any entry.
    tails = [_line_tail(encoded, end)[: max(closing - end, 0)] for _start, end in spans]
    # Each comment keeps the spacing in front of it, so aligned comments
    # stay aligned.
    comments = [
        tail[len(tail[: tail.index(b"#")].rstrip()) :].rstrip() if b"#" in tail else b""
        for tail in tails
    ]
    for slot in reversed(range(len(spans))):
        start, end = spans[slot]
        source = order[slot]
        if source == slot:
            # An entry that stays put keeps its line byte for byte.
            continue
        if own_lines:
            tail = tails[slot]
            separator = tail[: tail.index(b"#")].rstrip() if b"#" in tail else tail
            comment = comments[source]
            replacement = texts[source] + separator.rstrip() + comment
            end += len(tail)
            if comment and end == closing:
                # The closing bracket follows on this line: move it to its
                # own line, so the comment doesn't swallow it.
                line = _line_text(encoded_lines, container.lineno)
                indent = line[: len(line) - len(line.lstrip())]
                replacement += f"{_newline(encoded)}{indent}".encode("utf-8")
        else:
            replacement = texts[source]
        encoded = encoded[:start] + replacement + encoded[end:]
    return encoded


def _has_unpacking(call):
    return any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    )


def _settings_argument(node):
    """The settings argument of a Streamer(...) entry, or None without one.

    Raises ConfigEditError when the dashboard can't edit it safely. A literal
    None counts as no settings.
    """
    if _has_unpacking(node):
        # Streamer("x", **OPTIONS) may already carry settings; adding a
        # settings keyword could repeat it.
        raise ConfigEditError(
            f"The entry for {_streamer_value(node)} in config.py uses * or ** "
            "arguments, so the dashboard can't change its settings safely. "
            "Edit them in config.py instead."
        )
    settings_keyword = _call_keyword(node, "settings")
    if settings_keyword is not None:
        settings = settings_keyword.value
    else:
        # Streamer(username, settings) also takes settings positionally.
        settings = node.args[1] if len(node.args) > 1 else None
    if settings is None or (
        isinstance(settings, ast.Constant) and settings.value is None
    ):
        return settings
    if not (
        isinstance(settings, ast.Call)
        and isinstance(settings.func, ast.Name)
        and settings.func.id == "StreamerSettings"
        and not settings.args
        and not _has_unpacking(settings)
    ):
        raise ConfigEditError(
            f"The settings for {_streamer_value(node)} in config.py aren't "
            "written as StreamerSettings(...), so the dashboard can't change "
            "them without losing settings. Edit them in config.py instead."
        )
    return settings


def _plain_call(node, name):
    """Whether node is a call of the bare name without * or ** arguments."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
        and not _has_unpacking(node)
    )


def _is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def _enum_member(node, enum_name, members):
    """The member name of enum_name.MEMBER, or _UNREADABLE."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == enum_name
        and node.attr in members
    ):
        return node.attr
    return _UNREADABLE


def _number(node):
    """A number literal, signed or not (repr(-1) parses as a unary minus)."""
    sign = 1
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        sign = -1 if isinstance(node.op, ast.USub) else 1
        node = node.operand
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
        and _exact_in_javascript(node.value)
        # 1e999 is a float Python reads as infinity, which JSON can't hold.
        # (math.isfinite() of a huge int raises, so only floats get there.)
        and (isinstance(node.value, int) or math.isfinite(node.value))
    ):
        return sign * node.value
    return _UNREADABLE


# The largest integer a JavaScript number holds exactly: the dashboard would
# round a larger one and write it back changed.
MAX_SAFE_INTEGER = 2**53 - 1


def _exact_in_javascript(value):
    return not isinstance(value, int) or abs(value) <= MAX_SAFE_INTEGER


def _read_filter_condition(node):
    """A FilterCondition(...) as {"by", "where", "value"}, None for None, or
    _UNREADABLE when it isn't written with plain values."""
    if _is_none(node):
        return None
    arguments = _filter_arguments(node)
    if arguments is _UNREADABLE:
        return _UNREADABLE
    by = _enum_member(arguments["by"], "OutcomeKeys", FILTER_OUTCOME_KEYS)
    if (
        by is _UNREADABLE
        and isinstance(arguments["by"], ast.Constant)
        and isinstance(arguments["by"].value, str)
        and arguments["by"].value.upper() in FILTER_OUTCOME_KEYS
        and arguments["by"].value == arguments["by"].value.lower()
    ):
        # OutcomeKeys' attributes are these lower-case strings.
        by = arguments["by"].value.upper()
    where = _enum_member(arguments["where"], "Condition", FILTER_CONDITIONS)
    value = _number(arguments["value"])
    if any(item is _UNREADABLE for item in (by, where, value)):
        return _UNREADABLE
    return {"by": by, "where": where, "value": value}


def _filter_arguments(node):
    """FilterCondition(...)'s by, where and value nodes, given positionally or
    by keyword, or _UNREADABLE."""
    if not _plain_call(node, "FilterCondition") or len(node.args) > 3:
        return _UNREADABLE
    arguments = dict(zip(FILTER_CONDITION_FIELDS, node.args))
    for keyword in node.keywords:
        if keyword.arg == "decision":
            # Accepted and ignored by FilterCondition.
            continue
        if keyword.arg not in FILTER_CONDITION_FIELDS or keyword.arg in arguments:
            return _UNREADABLE
        arguments[keyword.arg] = keyword.value
    if set(arguments) != set(FILTER_CONDITION_FIELDS):
        return _UNREADABLE
    return arguments


def _read_bet_field(name, node):
    """A BetSettings keyword's value as the dashboard shows it (None when it
    inherits), or _UNREADABLE."""
    if _is_none(node):
        return None
    if name in BET_ENUM_FIELDS:
        return _enum_member(node, *BET_ENUM_FIELDS[name])
    if name == "filter_condition":
        return _read_filter_condition(node)
    if name == "stealth_mode":
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return node.value
        return _UNREADABLE
    return _number(node)


def _editable_bet_field(name, node):
    """Whether the dashboard can replace a bet field's value without losing
    what config.py says: one it reads, or a plain literal it can't show
    (max_points=2**53 written out, strategy="SMART")."""
    if _read_bet_field(name, node) is not _UNREADABLE:
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant)


def _bet_keywords(node):
    """The argument nodes of a bet setting, by field.

    None when there is no bet (the setting is left out or None, so all of it
    is inherited), and _UNREADABLE unless it is BetSettings(...) with
    arguments the dashboard knows, positional (in BetSettings' order) or
    keyword, none unpacked.
    """
    if node is None or _is_none(node):
        return None
    if not _plain_call(node, "BetSettings") or len(node.args) > len(
        BET_POSITIONAL_FIELDS
    ):
        return _UNREADABLE
    keywords = dict(zip(BET_POSITIONAL_FIELDS, node.args))
    for keyword in node.keywords:
        if keyword.arg not in BET_SETTING_NAMES or keyword.arg in keywords:
            return _UNREADABLE
        keywords[keyword.arg] = keyword.value
    return keywords


def _read_bet(node):
    """The bet fields node sets, leaving out those it can't read or inherits."""
    keywords = _bet_keywords(node)
    if not isinstance(keywords, dict):
        return {}
    fields = {}
    for name, value_node in keywords.items():
        value = _read_bet_field(name, value_node)
        if value is not _UNREADABLE and value is not None:
            fields[name] = value
    return fields


def _editable_setting(value, name):
    """Whether the dashboard can replace this StreamerSettings value without
    losing what config.py says: a literal or a ChatPresence member."""
    if name == "bet":
        keywords = _bet_keywords(value)
        return keywords is not _UNREADABLE and all(
            _read_bet_field(field, node) is not _UNREADABLE
            for field, node in (keywords or {}).items()
        )
    if isinstance(value, ast.Constant) or _number(value) is not _UNREADABLE:
        return True
    return (
        name == "chat"
        and _enum_member(value, "ChatPresence", CHAT_PRESENCES) is not _UNREADABLE
    )


def _readable_setting(value, name):
    """Whether the dashboard reads this StreamerSettings value as the miner
    uses it: None (inherited) or a value of the type the dialog shows.

    A literal of another type, such as points_limit="1000" (which the miner
    converts) or 1e999, is shown as unknown, but can still be replaced
    (_editable_setting).
    """
    if name == "bet":
        return _editable_setting(value, name)
    if _is_none(value):
        return True
    if name == "chat":
        return _enum_member(value, "ChatPresence", CHAT_PRESENCES) is not _UNREADABLE
    constant = value.value if isinstance(value, ast.Constant) else _UNREADABLE
    if name in STREAMER_BOOLEAN_SETTINGS:
        return isinstance(constant, bool)
    if name == "streak_only":
        return isinstance(constant, bool) or (
            isinstance(constant, int) and 0 < constant <= MAX_SAFE_INTEGER
        )
    if name == "points_limit":
        return (
            isinstance(constant, int)
            and not isinstance(constant, bool)
            and 0 <= constant <= MAX_SAFE_INTEGER
        )
    if name == "gift_sub_message":
        # A line break or another character a text box can't show would be
        # shown changed.
        return isinstance(constant, str) and _single_line(constant)
    return False


_DYNAMIC_NAMES = {"globals", "vars", "locals", "exec", "eval", "setattr", "delattr"}


def _miner_config_readable(tree):
    """Whether MINER_CONFIG is exactly its literal dict when the miner runs.

    That holds when it's bound once, to a dict literal with plain string keys
    and at most one streamer_settings, and the rest of the file only reads
    other keys from it (MINER_CONFIG["username"]). Anything else, such as a
    later change, an alias, or globals() and exec, may change it in ways the
    dashboard can't follow.
    """
    miner = _assignment(tree, "MINER_CONFIG")
    if not isinstance(miner, ast.Dict) or not all(
        isinstance(key, ast.Constant) and isinstance(key.value, str)
        for key in miner.keys
    ):
        return False
    # Every key is a string constant (checked above).
    if [key.value for key in cast("list[ast.Constant]", miner.keys)].count(
        "streamer_settings"
    ) > 1:
        return False
    # MINER_CONFIG = ALIAS = {...} or a walrus inside the dict gives another
    # name to the dict or its defaults.
    statement = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign) and node.value is miner
    )
    if len(statement.targets) != 1 or any(
        isinstance(node, ast.NamedExpr) for node in ast.walk(miner)
    ):
        return False
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    bindings = 0
    for node in ast.walk(tree):
        if (
            (isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMES)
            or (isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_NAMES)
            or (isinstance(node, ast.alias) and node.name in _DYNAMIC_NAMES)
        ):
            # globals(), builtins.exec(...), from builtins import exec as run
            return False
        if isinstance(node, ast.alias) and node.name == "*":
            # A star import can bind any name, MINER_CONFIG included.
            return False
        if not isinstance(node, (ast.Name, ast.Constant)) and any(
            value == "MINER_CONFIG"
            or (isinstance(value, list) and "MINER_CONFIG" in value)
            for _field, value in ast.iter_fields(node)
        ):
            # Any other node naming MINER_CONFIG binds or declares it: an
            # import alias, def, class, argument, except or match capture
            # (including {**MINER_CONFIG}), global or nonlocal.
            return False
        if not (isinstance(node, ast.Name) and node.id == "MINER_CONFIG"):
            continue
        if not isinstance(node.ctx, ast.Load):
            bindings += 1
            continue
        parent = parents.get(node)
        if (
            isinstance(parent, ast.Subscript)
            and parent.value is node
            and isinstance(parent.ctx, ast.Load)
        ):
            key = parent.slice
        elif (
            isinstance(parent, ast.Attribute)
            and parent.attr == "get"
            and isinstance(parents.get(parent), ast.Call)
            # parents[parent] is that ast.Call (checked on the line above).
            and cast(ast.Call, parents[parent]).func is parent
            and cast(ast.Call, parents[parent]).args
        ):
            # MINER_CONFIG.get("username")
            key = cast(ast.Call, parents[parent]).args[0]
        else:
            return False
        if not (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and key.value != "streamer_settings"
        ):
            return False
    return bindings == 1


def _streamers_readable(tree):
    """Whether STREAMERS is exactly its literal list when the miner runs.

    That holds when it's bound once, to a list literal no walrus names a
    part of, and nothing else in the file uses the name: a later
    STREAMERS[0].settings.bet.percentage = 25, a loop over it, an alias,
    globals() or exec may change the settings in ways the dashboard can't
    follow.
    """
    streamers = _assignment(tree, "STREAMERS")
    if not isinstance(streamers, ast.List):
        return False
    statement = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign) and node.value is streamers
    )
    if len(statement.targets) != 1 or any(
        isinstance(node, ast.NamedExpr) for node in ast.walk(streamers)
    ):
        return False
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    bindings = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and _names_other_global(node, parents):
            # globals()["MINER_CONFIG"]: another name's value.
            continue
        if (
            (isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMES)
            or (isinstance(node, ast.Attribute) and node.attr in _DYNAMIC_NAMES)
            or (isinstance(node, ast.alias) and node.name in _DYNAMIC_NAMES)
        ):
            return False
        if (
            isinstance(node, ast.alias)
            and node.name == "*"
            # An alias's parent is its Import or ImportFrom statement.
            and cast(ast.stmt, parents[node]).lineno > statement.lineno
        ):
            # A star import after STREAMERS = [...] may bind it again.
            return False
        if isinstance(node, ast.Name) and node.id == "STREAMERS":
            if isinstance(node.ctx, ast.Load):
                return False
            bindings += 1
            continue
        # StreamerSource.STREAMERS is another object's attribute; any other
        # node naming STREAMERS binds or declares it (an import alias, def,
        # argument, global, ...).
        if not isinstance(node, (ast.Name, ast.Constant, ast.Attribute)) and any(
            value == "STREAMERS" or (isinstance(value, list) and "STREAMERS" in value)
            for _field, value in ast.iter_fields(node)
        ):
            return False
    return bindings == 1


def _names_other_global(node, parents):
    """Whether node is globals() (or vars(), locals()) in
    globals()["NAME"] for a NAME other than STREAMERS."""
    call = parents.get(node)
    subscript = parents.get(call)
    return (
        node.id in ("globals", "vars", "locals")
        and isinstance(call, ast.Call)
        and call.func is node
        and not call.args
        and not call.keywords
        and isinstance(subscript, ast.Subscript)
        and subscript.value is call
        and isinstance(subscript.slice, ast.Constant)
        and isinstance(subscript.slice.value, str)
        and subscript.slice.value != "STREAMERS"
    )


def _require_streamers_readable(tree):
    if not _streamers_readable(tree):
        raise ConfigEditError(
            "config.py uses STREAMERS after setting it (or sets it more than "
            "once), so the dashboard can't tell which settings the miner "
            "gets. Edit the streamer settings in config.py instead."
        )
    _require_settings_names_trusted(
        tree, _assignment(tree, "STREAMERS"), ("STREAMERS",)
    )


def _settings_import_module(name):
    """The module config.py imports a name the settings use from, or None
    for another name."""
    if name in BET_IMPORT_NAMES:
        return BET_IMPORT_MODULE
    if name in ("Streamer", "StreamerSettings"):
        return STREAMER_IMPORT_MODULE
    if name == "ChatPresence":
        return CHAT_IMPORT_MODULE
    return None


def _require_settings_names_trusted(tree, node, used_in):
    """Refuse reading node's settings when config.py may bind a name they
    use (BetSettings, Strategy, ...) to something other than the miner's
    own, such as a wrapper that changes the values: the dashboard reads
    BetSettings(percentage=5) as a percentage of 5."""
    names = sorted(
        {
            item.id
            for item in ast.walk(node)
            if isinstance(item, ast.Name) and _settings_import_module(item.id)
        }
    )
    for name in names:
        _require_import_unshadowed(
            tree, f"from {_settings_import_module(name)} import {name}", used_in
        )


def _settings_names_trusted(tree, node, used_in):
    try:
        _require_settings_names_trusted(tree, node, used_in)
    except ConfigEditError:
        return False
    return True


def _inherited_setting_unknown(tree, name):
    """Whether the global default for a streamer setting can't be read.

    The dashboard then shows the built-in default, which may be wrong.
    """
    defaults = _streamer_defaults_node(tree)
    if defaults is _UNREADABLE:
        return True
    if defaults is None:
        return False
    value = _default_setting_node(defaults, name)
    return value is not None and not _readable_setting(value, name)


def _inherited_bet_field_unknown(tree, field):
    """Whether the global default for one bet field can't be read."""
    defaults = _streamer_defaults_node(tree)
    if defaults is _UNREADABLE:
        return True
    if defaults is None:
        return False
    keywords = _bet_keywords(_default_setting_node(defaults, "bet"))
    if keywords is _UNREADABLE:
        return True
    node = (keywords or {}).get(field)
    return node is not None and _read_bet_field(field, node) is _UNREADABLE


def _setting_keys():
    """Every setting the dialog shows: a bet field as "bet.<field>"."""
    return {name for name in STREAMER_SETTING_NAMES if name != "bet"} | {
        f"bet.{field}" for field in BET_SETTING_NAMES
    }


def _inherited_unknown_keys(tree):
    """The settings (as _setting_keys names them) whose global default
    config.py sets in a way the dashboard can't read."""
    defaults = _streamer_defaults_node(tree)
    if defaults is _UNREADABLE:
        return _setting_keys()
    if defaults is None:
        return set()
    unknown = set()
    for name in STREAMER_SETTING_NAMES - {"bet"}:
        value = _default_setting_node(defaults, name)
        if value is not None and not _readable_setting(value, name):
            unknown.add(name)
    keywords = _bet_keywords(_default_setting_node(defaults, "bet"))
    if keywords is _UNREADABLE:
        return unknown | {f"bet.{field}" for field in BET_SETTING_NAMES}
    for field, node in (keywords or {}).items():
        if _read_bet_field(field, node) is _UNREADABLE:
            unknown.add(f"bet.{field}")
    return unknown


def _streamer_access(node, inherited_unknown):
    """What the dashboard can't show or change for one streamers entry.

    Returns (unknown, locked) as sets of _setting_keys names. unknown are
    the settings whose value the dashboard can't read, set for the streamer
    or inherited; locked are those the dashboard refuses to change because
    the entry writes them in a way it can't edit.
    """
    if not isinstance(node, ast.Call):
        return set(inherited_unknown), set()
    try:
        settings = _settings_argument(node)
    except ConfigEditError:
        return _setting_keys(), _setting_keys()
    if not isinstance(settings, ast.Call):
        return set(inherited_unknown), set()
    unknown = set()
    locked = set()
    explicit = set()
    for keyword in settings.keywords:
        name = keyword.arg
        if name == "bet":
            fields = _bet_keywords(keyword.value)
            if fields is _UNREADABLE:
                bet_keys = {f"bet.{field}" for field in BET_SETTING_NAMES}
                unknown |= bet_keys
                locked |= bet_keys
                explicit |= bet_keys
                continue
            for field, value in (fields or {}).items():
                key = f"bet.{field}"
                if _read_bet_field(field, value) is _UNREADABLE:
                    unknown.add(key)
                    explicit.add(key)
                    if not _editable_bet_field(field, value):
                        locked.add(key)
                elif not _is_none(value):
                    explicit.add(key)
            continue
        if name not in STREAMER_SETTING_NAMES:
            continue
        if not _readable_setting(keyword.value, name):
            unknown.add(name)
            explicit.add(name)
            if not _editable_setting(keyword.value, name):
                locked.add(name)
        elif not _is_none(keyword.value):
            explicit.add(name)
    unknown |= set(inherited_unknown) - explicit
    return unknown, locked


def _streamer_defaults_node(tree, require_readable=True):
    """MINER_CONFIG's streamer_settings: None when it sets none, and
    _UNREADABLE when it isn't a literal the dashboard can read.

    With require_readable, also _UNREADABLE when MINER_CONFIG itself may not
    be what the miner runs with (_miner_config_readable).
    """
    if require_readable and not _miner_config_readable(tree):
        return _UNREADABLE
    defaults = _dict_item(_assignment(tree, "MINER_CONFIG"), "streamer_settings")
    if defaults is None or _is_none(defaults):
        return None
    if require_readable and not _settings_names_trusted(
        tree, defaults, ("MINER_CONFIG",)
    ):
        return _UNREADABLE
    if isinstance(defaults, ast.Dict):
        return _UNREADABLE if None in defaults.keys else defaults
    if (
        isinstance(defaults, ast.Call)
        and isinstance(defaults.func, ast.Name)
        and defaults.func.id in ("StreamerSettings", "dict")
        and not defaults.args
        and not _has_unpacking(defaults)
    ):
        return defaults
    return _UNREADABLE


def _default_setting_node(defaults, name):
    """The node streamer_settings (a dict or a call) gives name, or None."""
    if isinstance(defaults, ast.Dict):
        return _dict_item(defaults, name)
    keyword = _call_keyword(defaults, name)
    return keyword.value if keyword is not None else None


def _require_editable_settings(config_path, username, names):
    """Refuse a settings update the dashboard can't apply faithfully.

    The dashboard shows defaults for settings it can't read, so a submitted
    value that looks unchanged may still differ from config.py. names are
    the settings the dashboard submitted (a dict, whose "bet" holds the bet
    fields submitted). Returns the names whose inherited value can't be read,
    which must be written even when they look unchanged: a bet field as
    "bet.<field>".
    """
    if not names:
        return set()
    bet_fields = names.get("bet") if isinstance(names, dict) else None
    bet_fields = list(bet_fields) if isinstance(bet_fields, dict) else []
    encoded = _read_config_bytes(config_path)
    node = next(
        (
            node
            for node in _streamers_list(encoded).elts
            if _streamer_key(node) == username
        ),
        None,
    )
    tree = ast.parse(encoded)
    settings = (
        _settings_argument(node)
        if node is not None and isinstance(node, ast.Call)
        else None
    )
    explicit = set()
    explicit_bet = set()
    forced: set[str] = set()
    if isinstance(settings, ast.Call):
        for name in names:
            keyword = _call_keyword(settings, name)
            if keyword is None:
                continue
            if name == "bet":
                explicit_bet, forced_bet = _require_editable_bet(
                    _streamer_value(node), keyword.value, bet_fields
                )
                forced.update(f"bet.{field}" for field in forced_bet)
                continue
            if not _editable_setting(keyword.value, name):
                raise ConfigEditError(
                    f"{name} for {_streamer_value(node)} in config.py isn't a "
                    "plain value, so the dashboard can't change it safely. "
                    "Edit it in config.py instead."
                )
            if not _is_none(keyword.value):
                explicit.add(name)
                if not _readable_setting(keyword.value, name):
                    # Shown with a stand-in (points_limit="1000"), so a
                    # submitted value equal to that must still be written.
                    forced.add(name)
    # A streamer the edit adds, or a setting its entry leaves out, inherits.
    unknown = {
        name
        for name in names
        if name != "bet"
        and name not in explicit
        and _inherited_setting_unknown(tree, name)
    }
    unknown.update(
        f"bet.{field}"
        for field in bet_fields
        if field not in explicit_bet and _inherited_bet_field_unknown(tree, field)
    )
    return unknown | forced


def _require_editable_bet(username, node, fields):
    """Refuse changing the bet fields of a streamer's bet setting, node, that
    the dashboard can't replace. Returns the fields it sets itself, and
    those of them it can't read, which are written even when the value
    submitted equals the one shown in their place."""
    keywords = _bet_keywords(node)
    if keywords is _UNREADABLE:
        raise ConfigEditError(
            f"The bet settings for {username} in config.py aren't written as "
            "BetSettings(...) with plain values, so the dashboard can't change "
            "them without losing settings. Edit them in config.py instead."
        )
    explicit = set()
    forced = set()
    for field in fields:
        value = (keywords or {}).get(field)
        if value is None:
            continue
        if not _editable_bet_field(field, value):
            raise ConfigEditError(
                f"The bet {field} for {username} in config.py isn't a plain "
                "value, so the dashboard can't change it safely. Edit it in "
                "config.py instead."
            )
        if not _is_none(value):
            explicit.add(field)
            if _read_bet_field(field, value) is _UNREADABLE:
                forced.add(field)
    return explicit, forced


def _render_setting(name, value):
    return f"ChatPresence.{value}" if name == "chat" else repr(value)


def _render_bet_field(name, value, used_names):
    """The source text for a bet field's value; adds the names it uses."""
    if value is None:
        return "None"
    if name in BET_ENUM_FIELDS:
        enum_name = BET_ENUM_FIELDS[name][0]
        used_names.add(enum_name)
        return f"{enum_name}.{value}"
    if name == "filter_condition":
        used_names.add("FilterCondition")
        rendered = {
            part: _render_filter_argument(part, value[part], used_names)
            for part in FILTER_CONDITION_FIELDS
        }
        return (
            f"FilterCondition(by={rendered['by']}, "
            f"where={rendered['where']}, value={rendered['value']})"
        )
    return repr(value)


def _render_filter_argument(part, value, used_names):
    if part == "by":
        used_names.add("OutcomeKeys")
        return f"OutcomeKeys.{value}"
    if part == "where":
        used_names.add("Condition")
        return f"Condition.{value}"
    return repr(value)


def _splice_filter_condition(encoded, node, value, used_names):
    """Change only the arguments of the readable FilterCondition(...) node
    that differ from value, keeping the rest of it as written."""
    current = _read_filter_condition(node)
    arguments = _filter_arguments(node)
    keywords = {keyword.arg: keyword for keyword in node.keywords}
    changed = [
        part
        for part in FILTER_CONDITION_FIELDS
        if not _same_setting(current[part], value[part])
    ]
    # Last in the file first, so the earlier ones stay where they were.
    for part in sorted(
        changed,
        key=lambda part: (arguments[part].lineno, arguments[part].col_offset),
        reverse=True,
    ):
        encoded = _replace_value(
            encoded,
            arguments[part],
            _render_filter_argument(part, value[part], used_names),
            keyword=keywords.get(part),
            label=f"bet filter's {part}",
        )
    return encoded


def _comments_inside(encoded, start, end):
    """The comments between byte offsets start and end, in order."""
    encoded_lines = encoded.splitlines(keepends=True)
    found = []
    for lineno, text in _comments_with_columns(encoded):
        line = encoded_lines[lineno - 1]
        if lineno == 1 and line.startswith(codecs.BOM_UTF8):
            line = line[len(codecs.BOM_UTF8) :]
        column, text = text
        # tokenize counts characters; ast and the offsets here count bytes.
        offset = _byte_offset(
            encoded_lines,
            lineno,
            len(line.decode("utf-8", "replace")[:column].encode("utf-8")),
        )
        if start <= offset < end:
            found.append(text)
    return found


def _comments_with_columns(encoded):
    """(line, (column, text)) for every comment in encoded; the column
    counts characters."""
    # BytesIO.readline splits only at LF, so a file with CR line breaks
    # would read as one line. bytes.splitlines() breaks where Python does.
    lines = iter(encoded.splitlines(keepends=True))
    return [
        (token.start[0], (token.start[1], token.string))
        for token in tokenize.tokenize(lambda: next(lines, b""))
        if token.type == tokenize.COMMENT
    ]


def _replace_value(encoded, value, rendered, keyword=None, label="setting"):
    """Replace the node value with the source text rendered.

    Comments inside the old value move to their own lines above keyword,
    the keyword argument it is the value of. Without a keyword starting its
    own line to put them above, an edit that would lose them is refused.
    """
    encoded_lines = encoded.splitlines(keepends=True)
    start, end = _node_span(encoded_lines, value)
    comments = _comments_inside(encoded, start, end)
    updated = encoded[:start] + rendered.encode("utf-8") + encoded[end:]
    if not comments:
        return updated
    if keyword is not None:
        line_start = _byte_offset(encoded_lines, keyword.lineno, 0)
        keyword_start = _byte_offset(encoded_lines, keyword.lineno, keyword.col_offset)
        indent = encoded[line_start:keyword_start]
        if not indent.strip():
            newline = _newline(encoded).encode("utf-8")
            moved = b"".join(
                indent + comment.encode("utf-8") + newline for comment in comments
            )
            return updated[:line_start] + moved + updated[line_start:]
    raise ConfigEditError(
        f"The {label} in config.py has comments inside it that the dashboard "
        "would lose. Edit it in config.py instead."
    )


def _set_streamer_settings(encoded, key, changed, used_names=None):
    """Write changed settings into the streamer's entry. used_names collects
    the Bet names the written text refers to."""
    used_names = set() if used_names is None else used_names
    for name, value in changed.items():
        if name == "bet":
            encoded = _set_bet_settings(encoded, key, value, used_names)
        else:
            encoded = _set_streamer_setting(
                encoded, key, name, _render_setting(name, value)
            )
    return encoded


def _streamer_settings_call(encoded, key):
    """The streamer's entry and its StreamerSettings(...) node (or None)."""
    node = next(
        node for node in _streamers_list(encoded).elts if _streamer_key(node) == key
    )
    settings = _settings_argument(node) if isinstance(node, ast.Call) else None
    return node, settings if isinstance(settings, ast.Call) else None


def _set_bet_settings(encoded, key, changed, used_names):
    fields = [field for field in BET_SETTING_DEFAULTS if field in changed]
    # None hands the field back to streamer_settings (see BET_INHERITABLE_FIELDS).
    inherited = [
        field
        for field in fields
        if changed[field] is None and field in BET_INHERITABLE_FIELDS
    ]
    fields = [field for field in fields if field not in inherited]
    _node, settings = _streamer_settings_call(encoded, key)
    keyword = _call_keyword(settings, "bet") if settings is not None else None
    if keyword is None or _is_none(keyword.value):
        # The streamer inherits its whole bet already: there is nothing to
        # remove, and a bet with the other fields is given to it.
        if not fields:
            return encoded
        used_names.add("BetSettings")
        arguments = ", ".join(
            f"{field}={_render_bet_field(field, changed[field], used_names)}"
            for field in fields
        )
        return _set_streamer_setting(encoded, key, "bet", f"BetSettings({arguments})")
    for field in inherited:
        encoded = _remove_bet_field(encoded, key, field)
    for field in fields:
        node, settings = _streamer_settings_call(encoded, key)
        bet = _call_keyword(settings, "bet").value
        arguments = _bet_keywords(bet)
        if arguments is _UNREADABLE:
            raise ConfigEditError(
                f"The bet settings for {_streamer_value(node)} in config.py "
                "aren't written as BetSettings(...) with plain values, so the "
                "dashboard can't change them without losing settings. Edit "
                "them in config.py instead."
            )
        current = arguments.get(field)
        if (
            field == "filter_condition"
            and changed[field] is not None
            and current is not None
            and isinstance(_read_filter_condition(current), dict)
        ):
            encoded = _splice_filter_condition(
                encoded, current, changed[field], used_names
            )
            continue
        rendered = _render_bet_field(field, changed[field], used_names)
        if current is not None:
            # A keyword's value or a positional argument alike.
            encoded = _replace_value(
                encoded,
                current,
                rendered,
                keyword=_call_keyword(bet, field),
                label=f"bet {field} for {_streamer_value(node)}",
            )
        else:
            encoded = _insert_item_bytes(
                encoded, bet, f"{field}={rendered}", inline=True
            )
    return encoded


def _remove_bet_field(encoded, key, field):
    """Remove the streamer's own value of a bet field, so it inherits the one
    streamer_settings gives (copy_values_if_none). A field it doesn't set is
    left as it is.

    A keyword argument is removed. One given positionally becomes None, which
    inherits the same way: removing it would move the arguments after it.
    Comments the removal would take with it move to their own lines above
    the keyword; when the keyword shares its line with something else, the
    edit is refused instead.
    """
    node, bet, current = _bet_argument(encoded, key, field)
    if current is None or _is_none(current):
        return encoded
    label = f"bet {field} for {_streamer_value(node)}"
    keyword = _call_keyword(bet, field)
    if keyword is None:
        return _replace_value(encoded, current, "None", label=label)
    comments = [text for _line, text in _comments(encoded)]
    updated = _without_call_keyword(encoded, bet, keyword, label)
    lost = _lost_comments(comments, updated)
    if lost:
        encoded_lines = encoded.splitlines(keepends=True)
        line_start = _byte_offset(encoded_lines, keyword.lineno, 0)
        keyword_start = _byte_offset(encoded_lines, keyword.lineno, keyword.col_offset)
        indent = encoded[line_start:keyword_start]
        if not indent.strip():
            newline = _newline(encoded).encode("utf-8")
            moved = b"".join(
                indent + comment.encode("utf-8") + newline for comment in lost
            )
            encoded = encoded[:line_start] + moved + encoded[line_start:]
            _node, bet, _current = _bet_argument(encoded, key, field)
            updated = _without_call_keyword(
                encoded, bet, _call_keyword(bet, field), label
            )
            lost = _lost_comments(comments, updated)
    if lost:
        raise ConfigEditError(
            f"The {label} in config.py shares its line with comments that the "
            "dashboard would lose. Edit it in config.py instead."
        )
    return updated


def _bet_argument(encoded, key, field):
    """The streamer's entry, its BetSettings(...) node and the node it gives
    field (None when it doesn't give one)."""
    node, settings = _streamer_settings_call(encoded, key)
    bet = _call_keyword(settings, "bet").value
    arguments = _bet_keywords(bet)
    if arguments is _UNREADABLE:
        raise ConfigEditError(
            f"The bet settings for {_streamer_value(node)} in config.py "
            "aren't written as BetSettings(...) with plain values, so the "
            "dashboard can't change them without losing settings. Edit "
            "them in config.py instead."
        )
    return node, bet, arguments.get(field)


def _lost_comments(comments, updated):
    """The comments, in order, that updated no longer has."""
    remaining = collections.Counter(text for _line, text in _comments(updated))
    lost = []
    for text in comments:
        if remaining[text]:
            remaining[text] -= 1
        else:
            lost.append(text)
    return lost


def _without_call_keyword(encoded, call, keyword, label):
    """encoded without the keyword argument of call, its comma and, when it
    has its lines to itself, those lines (as _remove_list_item removes a
    list's entry)."""
    encoded_lines = encoded.splitlines(keepends=True)
    items = sorted(
        _container_children(call), key=lambda item: (item.lineno, item.col_offset)
    )
    # _remove_list_item starts the first item's search after the opening
    # parenthesis, which follows the called name.
    position = _byte_offset(
        encoded_lines, call.func.end_lineno, call.func.end_col_offset
    )
    while encoded[position : position + 1] != b"(":
        if encoded[position : position + 1] == b"#":
            position += len(_line_tail(encoded, position))
        else:
            position += 1
    lineno = _line_number(encoded, position)
    arguments = types.SimpleNamespace(
        elts=items,
        lineno=lineno,
        col_offset=position - _byte_offset(encoded_lines, lineno, 0),
        end_lineno=call.end_lineno,
        end_col_offset=call.end_col_offset,
    )
    try:
        updated, _lines = _remove_list_item(encoded, arguments, items.index(keyword))
        ast.parse(updated)
    except (SyntaxError, ValueError, tokenize.TokenError, ConfigEditError):
        raise ConfigEditError(
            f"The {label} in config.py is written in a way the dashboard can't "
            "remove it from. Edit it in config.py instead."
        ) from None
    return updated


def _set_streamer_setting(encoded, key, name, rendered):
    """Set one StreamerSettings keyword to the source text rendered."""
    streamers = _streamers_list(encoded)
    node = next(node for node in streamers.elts if _streamer_key(node) == key)
    encoded_lines = encoded.splitlines(keepends=True)
    if isinstance(node, ast.Constant):
        start, end = _node_span(encoded_lines, node)
        # Keep the username literal exactly as written.
        replacement = (
            b"Streamer("
            + encoded[start:end]
            + f", settings=StreamerSettings({name}={rendered}))".encode("utf-8")
        )
        encoded = encoded[:start] + replacement + encoded[end:]
        return encoded
    settings = _settings_argument(node)
    if isinstance(settings, ast.Constant):
        # settings=None: replace the None, keyword or positional alike.
        start, end = _node_span(encoded_lines, settings)
        encoded = (
            encoded[:start]
            + f"StreamerSettings({name}={rendered})".encode("utf-8")
            + encoded[end:]
        )
        return encoded
    if settings is None:
        encoded = _insert_item_bytes(
            encoded,
            node,
            f"settings=StreamerSettings({name}={rendered})",
            inline=True,
        )
        return encoded
    keyword = _call_keyword(settings, name)
    if keyword is not None:
        encoded = _replace_value(
            encoded,
            keyword.value,
            rendered,
            keyword=keyword,
            label=f"{name} for {_streamer_value(node)}",
        )
    else:
        encoded = _insert_item_bytes(
            encoded, settings, f"{name}={rendered}", inline=True
        )
    return encoded


@_holding_config_mutex
def enable_analytics_dashboard(
    config_path,
    password,
    host="127.0.0.1",
    port=54455,
    refresh=5,
    days_ago=7,
    log_poll_interval=5,
):
    """Turn on the analytics dashboard for an *existing* configuration.

    Used for an explicit, in-the-moment user action - the Windows desktop
    shell's one-time "enable the dashboard?" prompt, or its on-demand
    "Enable dashboard" button, both in windows_launcher.py - rather than the
    silent first-run bootstrap in that module's
    ensure_windows_analytics_defaults(), which only ever touches a config it
    just created from the template. Because this path is a deliberate user
    choice, it goes through the same source-preserving AST edit machinery as
    every other dashboard-driven config change, keeping the rest of the
    user's file - formatting, comments, unrelated settings - untouched.

    Leaves ANALYTICS_CONFIG alone if it is already a literal dict (the user
    has existing analytics settings, just switched off - respect them
    rather than overwriting host/port/password with fresh defaults); only
    replaces it when it is still unset (e.g. `ANALYTICS_CONFIG = None`).
    """
    with _config_edit(config_path):
        source = _read_config_source(config_path)
        analytics_config_node = _assignment(ast.parse(source), "ANALYTICS_CONFIG")
        if analytics_config_node is None:
            raise ConfigEditError("ANALYTICS_CONFIG assignment not found in config.py.")
        if not isinstance(analytics_config_node, ast.Dict) and not (
            isinstance(analytics_config_node, ast.Constant)
            and analytics_config_node.value is None
        ):
            # Only an unset value gets the defaults: anything else, such as
            # dict(port=...), holds settings the defaults would replace.
            raise ConfigEditError(
                "ANALYTICS_CONFIG in config.py isn't a literal dictionary or "
                "None, so the dashboard can't turn it on without replacing "
                "its settings. Turn it on in config.py instead."
            )
        _set_dict_items(config_path, "MINER_CONFIG", {"enable_analytics": "True"})
        if isinstance(analytics_config_node, ast.Dict):
            return

        # The MINER_CONFIG edit may have shifted the assignment's source offsets.
        source = _read_config_source(config_path)
        analytics_config_node = _assignment(ast.parse(source), "ANALYTICS_CONFIG")

        rendered = (
            "{\n"
            f"    'host': {host!r},\n"
            f"    'port': {port},\n"
            f"    'refresh': {refresh},\n"
            f"    'days_ago': {days_ago},\n"
            f"    'password': {password!r},\n"
            f"    'log_poll_interval': {log_poll_interval},\n"
            "}"
        ).replace("\n", _newline(_read_config_bytes(config_path)))
        _replace_config_node(config_path, analytics_config_node, rendered)


@_holding_config_mutex
def set_miner_username(config_path, username):
    """Set MINER_CONFIG['username'] - the Twitch account the miner logs in
    as - on an existing configuration.

    Used by the Windows desktop shell's first-run setup prompt (see
    windows_launcher.py), shown when a config's username is still the
    bundled template's placeholder. Twitch account usernames follow the
    same character rules as a streamer username, so STREAMER_RE is reused
    for validation. Writes through the normal AST edit path, preserving
    the rest of the file untouched.
    """
    username = username.strip()
    if not STREAMER_RE.fullmatch(username):
        raise ConfigEditError("Enter a valid Twitch username.")
    with _config_edit(config_path):
        _set_dict_items(config_path, "MINER_CONFIG", {"username": repr(username)})
    return username


def _require_readable_source_priority(node):
    """Refuse a partial source update that would start from a guessed order.

    The update keeps the sources it isn't given in their current order, so
    that order must be readable: no entry (or None, which the miner also
    replaces with the default order), or a literal list of StreamerSource
    members. Anything else, such as a variable, would be read as missing and
    replaced with the default order.
    """
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return
    if isinstance(node, (ast.List, ast.Tuple)) and all(
        isinstance(item, ast.Attribute)
        and isinstance(item.value, ast.Name)
        and item.value.id == "StreamerSource"
        for item in node.elts
    ):
        return
    raise ConfigEditError(
        "MINER_CONFIG['streamer_source_priority'] in config.py isn't a plain "
        "list of StreamerSource values, so the dashboard can't change the "
        "stream sources without changing their order. Edit it in config.py "
        "instead."
    )


def _source_payload(payload):
    """The validated values, order, Category Drops override and Wildcard
    quests setting of a save."""
    values = payload.get("values") or {}
    if (
        not isinstance(values, dict)
        or set(values) - SOURCE_NAMES
        or any(not isinstance(value, bool) for value in values.values())
    ):
        raise ConfigEditError("Invalid stream source controls.")
    order = payload.get("order")
    if order is not None and (
        not isinstance(order, list)
        or any(not isinstance(name, str) for name in order)
        or sorted(order) != sorted(SOURCE_NAMES)
    ):
        raise ConfigEditError("Invalid stream source order.")
    override_streamer_drops = payload.get("category_drops_override_streamers")
    if override_streamer_drops is not None and not isinstance(
        override_streamer_drops, bool
    ):
        raise ConfigEditError("Category Drops override must be true or false.")
    wildcard_quests = payload.get("wildcard_quests")
    if wildcard_quests is not None and not isinstance(wildcard_quests, bool):
        raise ConfigEditError("Wildcard quests must be true or false.")
    return values, order, override_streamer_drops, wildcard_quests


def _write_source_priority(config_path, members):
    _ensure_config_import(
        config_path,
        "from TwitchChannelPointsMiner.classes.Settings import StreamerSource",
        ("MINER_CONFIG",),
    )
    _set_dict_items(
        config_path,
        "MINER_CONFIG",
        {
            "streamer_source_priority": "["
            + ", ".join(f"StreamerSource.{name}" for name in members)
            + "]"
        },
    )


def _update_sources(config_path, payload):
    """Save the Config tab's Stream sources.

    Each switch writes its source's own MINE_CONFIG setting, and only when it
    changes. The order is written to streamer_source_priority only when it
    differs from the order the miner runs now, so an unchanged save keeps
    the list as written, [] included.
    """
    values, order, override_streamer_drops, wildcard_quests = _source_payload(payload)
    tree = ast.parse(_read_config_source(config_path))
    miner_node = _assignment(tree, "MINER_CONFIG")
    if not isinstance(miner_node, ast.Dict):
        raise ConfigEditError("MINER_CONFIG must be a literal dictionary.")
    mine_node = _assignment(tree, "MINE_CONFIG")
    if not isinstance(mine_node, ast.Dict):
        raise ConfigEditError("MINE_CONFIG must be a literal dictionary.")
    # The switches show read-only; a save couldn't change what the miner gets.
    _require_config_dicts_unchanged(tree)
    written = [SOURCE_SWITCHES[name][0] for name in values]
    if override_streamer_drops is not None:
        written.append("category_drops_override_streamers")
    if wildcard_quests is not None:
        written.append(WILDCARD_QUESTS_KEY)
    for key in written:
        # Even for a value the save leaves as it is. wildcard_quests is
        # refused here when wildcard_quests_editable is False; the dashboard
        # then leaves it out of the save.
        _require_source_flag_editable(mine_node, key)
    for name, (key, _, _) in SOURCE_PREREQUISITES.items():
        # Turning a source on needs its prerequisite read as the miner
        # reads it: a later ** mapping or computed key can turn it off.
        if values.get(name) is True:
            _require_dict_edit_allowed(mine_node, "MINE_CONFIG", key)
            if _source_flag_unreadable(mine_node, key):
                raise ConfigEditError(
                    f"MINE_CONFIG[{key!r}] in config.py isn't True or False, "
                    "so the dashboard can't tell whether it is on. Edit it "
                    "in config.py instead."
                )
    for name in _locked_sources(mine_node):
        # Shown locked off: turning it on would change nothing.
        if values.get(name) is True:
            raise ConfigEditError(SOURCE_PREREQUISITES[name][2] + " Turn it on first.")
    # Before anything is read from the entry: a later ** mapping or computed
    # key may set the priority the miner uses.
    _require_dict_edit_allowed(miner_node, "MINER_CONFIG", "streamer_source_priority")
    priority_node = _dict_item(miner_node, "streamer_source_priority")
    _require_readable_source_priority(priority_node)

    mine_values = {}
    for name, enabled in values.items():
        key, default = SOURCE_SWITCHES[name]
        if _source_flag_true(mine_node, key, default) != enabled:
            mine_values[key] = repr(enabled)
    if override_streamer_drops is not None and override_streamer_drops != (
        _source_flag_true(mine_node, "category_drops_override_streamers")
    ):
        mine_values["category_drops_override_streamers"] = repr(override_streamer_drops)
    if wildcard_quests is not None and wildcard_quests != (
        _source_flag_true(mine_node, WILDCARD_QUESTS_KEY)
    ):
        mine_values[WILDCARD_QUESTS_KEY] = repr(wildcard_quests)
    followers_was_on = _source_flag_true(mine_node, "followers")
    followers_on = values.get("followers", followers_was_on) is True
    new_priority = None
    if order is not None and order != _source_order(priority_node):
        new_priority = [SOURCE_ENUM_BY_NAME[name] for name in order]
        if (
            followers_was_on
            and followers_on
            and _followers_watch_streak_unset(mine_node)
            and _followers_unlisted(priority_node)
        ):
            # The setting is missing or None, so the list decides, and the
            # list written now names Followers: the setting keeps their watch
            # streaks off, as the list did while Followers ran. (Turning
            # Followers on used to add it to the list, which brought them
            # back, so a save that turns it on writes nothing here.)
            _require_dict_edit_allowed(
                mine_node, "MINE_CONFIG", FOLLOWERS_WATCH_STREAK_KEY
            )
            mine_values[FOLLOWERS_WATCH_STREAK_KEY] = "False"
        elif (
            not followers_on
            and _followers_watch_streak_unset(mine_node)
            and _followers_unlisted(priority_node)
        ):
            # The list decides, and Followers is off. Writing a setting here
            # would change what a later save keeps: "False" would keep the
            # streaks off after the dashboard turns Followers on (that save
            # writes "True" only while it is unset), and "True" would turn
            # them on after a hand edit turns it on. So the list keeps leaving
            # Followers out, and both still go as they did before the setting.
            # Its place matters only once it runs, so it is kept where the
            # miner can still run it, when it can (see
            # _order_without_followers).
            new_priority = _order_without_followers(order)
            if _runs_in(new_priority) == [
                SOURCE_ENUM_BY_NAME[name] for name in _source_order(priority_node)
            ]:
                # Only Followers moved, and it can't run there: the list as
                # written already gives this order.
                new_priority = None
    if (
        followers_on
        and not followers_was_on
        and _followers_watch_streak_unset(mine_node)
    ):
        # Turning Followers on used to add it to the list, which gave its
        # channels watch streaks; the setting does that now. Also with a new
        # order that names Followers: a running miner keeps reading the list
        # it started with until a restart, while it applies this setting on
        # reload.
        _require_dict_edit_allowed(mine_node, "MINE_CONFIG", FOLLOWERS_WATCH_STREAK_KEY)
        mine_values[FOLLOWERS_WATCH_STREAK_KEY] = "True"
    if new_priority is not None:
        _write_source_priority(config_path, new_priority)
    if mine_values:
        _set_dict_items(config_path, "MINE_CONFIG", mine_values)


def _order_without_followers(order):
    """A non-empty streamer_source_priority without StreamerSource.FOLLOWERS
    for a posted order (UI names).

    The miner runs the sources a list leaves out after the listed ones, in
    the default order. The shortest start of the order without Followers
    that runs in the posted order is written, so Followers keeps its place;
    when none does (it was dragged first, or before a source the default
    order puts ahead of it), all the other sources are written and Followers
    runs last.
    """
    members = [SOURCE_ENUM_BY_NAME[name] for name in order if name != "followers"]
    wanted = [SOURCE_ENUM_BY_NAME[name] for name in order]
    for size in range(1, len(members) + 1):
        if _runs_in(members[:size]) == wanted:
            return members[:size]
    return members


def _runs_in(members):
    """The StreamerSource members, in the order the miner runs a list of
    distinct members: the listed ones, then the rest in the default order."""
    return members + [
        item for item in SOURCE_ENUM_BY_NAME.values() if item not in members
    ]


def _migrate_legacy_sources(config_path, payload):
    """Move a web-config.json "sources" entry into config.py the old way.

    It was saved before each source had its own setting, when the dashboard
    turned a source on by adding it to streamer_source_priority and off by
    taking it out, and wrote the Followers, Badges and Wildcard settings too.
    The Explicit streamers and Categories sources ran whatever the list said,
    so their own settings aren't written: they keep running, as they did.
    """
    # web-config.json predates wildcard_quests, so a legacy save has none.
    values, order, override_streamer_drops, _wildcard_quests = _source_payload(payload)
    for name in LEGACY_ALWAYS_ON_SOURCES:
        if values.get(name) is False:
            # It is still taken out of the list, as it always was, which
            # moves it after the sources the list names.
            logger.warning(
                "web-config.json turned the %s stream source off, but the "
                "miner still mines it, after the sources "
                "streamer_source_priority lists. To stop mining it, set %s to "
                "False in MINE_CONFIG.",
                name,
                repr(SOURCE_SWITCHES[name][0]),
            )
    if order is not None:
        values = {**values, **{name: True for name in LEGACY_ALWAYS_ON_SOURCES}}
    tree = ast.parse(_read_config_source(config_path))
    miner_node = _assignment(tree, "MINER_CONFIG")
    if not isinstance(miner_node, ast.Dict):
        raise ConfigEditError("MINER_CONFIG must be a literal dictionary.")
    _require_dict_edit_allowed(miner_node, "MINER_CONFIG", "streamer_source_priority")
    priority_node = _dict_item(miner_node, "streamer_source_priority")
    _require_readable_source_priority(priority_node)
    default_priority = list(SOURCE_ENUM_BY_NAME.values())
    stored_empty = (
        isinstance(priority_node, (ast.List, ast.Tuple)) and not priority_node.elts
    )
    priority = (
        # Only StreamerSource attributes (_require_readable_source_priority).
        [item.attr for item in cast("list[ast.Attribute]", priority_node.elts)]
        if isinstance(priority_node, (ast.List, ast.Tuple)) and not stored_empty
        else list(default_priority)
    )
    if order is not None:
        priority = [
            SOURCE_ENUM_BY_NAME[name]
            for name in order
            if values.get(name, SOURCE_ENUM_BY_NAME[name] in priority) is True
        ]
    else:
        for name, enabled in values.items():
            member = SOURCE_ENUM_BY_NAME[name]
            if enabled and member not in priority:
                priority.append(member)
            elif not enabled:
                # Every copy: a repeated member would keep the source on.
                priority = [item for item in priority if item != member]
    if not (stored_empty and priority == default_priority):
        # An empty list the save leaves in the default order stays [].
        _write_source_priority(config_path, priority)
    mine_values = {
        SOURCE_SWITCHES[name][0]: repr(enabled)
        for name, enabled in values.items()
        if name not in LEGACY_ALWAYS_ON_SOURCES
    }
    if override_streamer_drops is not None:
        mine_values["category_drops_override_streamers"] = repr(override_streamer_drops)
    # As the miner gets it; None when that can't be read from the file.
    followers_on = (
        values["followers"] if "followers" in values else read_followers_flag(tree)
    )
    streaks = _legacy_followers_watch_streak(tree, priority, followers_on)
    if streaks is not None:
        mine_values[FOLLOWERS_WATCH_STREAK_KEY] = streaks
    if mine_values:
        _set_dict_items(config_path, "MINE_CONFIG", mine_values)


def _legacy_followers_watch_streak(tree, priority, followers_on=True):
    """The followers_watch_streak to write after a legacy sources save, or None.

    The schema migration leaves the setting out while such a save is pending
    (it changes the list the value is read from), so it is read here from
    the list the save leaves, as the miner read it before the setting: on
    unless a non-empty list leaves StreamerSource.FOLLOWERS out.

    For such a list it is written ("False") only while Followers is on after
    the save. With Followers off (or unreadable) it is left out, so the list
    keeps deciding: a later hand edit that turns Followers on keeps the
    streaks off, as it did, and turning it on in the dashboard writes "True"
    (see _update_sources), as adding it to the list did. None also when
    config.py already has the setting, which is kept, or when the miner
    might get other dicts than the literal ones; the miner then still reads
    the list itself.
    """
    mine_node = _assignment(tree, "MINE_CONFIG")
    if not isinstance(mine_node, ast.Dict) or FOLLOWERS_WATCH_STREAK_KEY in {
        key.value for key in mine_node.keys if isinstance(key, ast.Constant)
    }:
        return None
    if any(name_may_change(tree, name) for name in ("MINER_CONFIG", "MINE_CONFIG")):
        return None
    try:
        _require_dict_edit_allowed(mine_node, "MINE_CONFIG", FOLLOWERS_WATCH_STREAK_KEY)
    except ConfigEditError:
        return None
    if not priority or "FOLLOWERS" in priority:
        return "True"
    # Off or unreadable: the list keeps deciding.
    return "False" if followers_on is True else None


def _write_logger_settings(config_path, values):
    rendered = {
        name: (
            f"logging.{value}"
            if name in {"console_level", "file_level"}
            else repr(value)
        )
        for name, value in values.items()
    }
    _require_logger_settings_editable(config_path)
    if {"console_level", "file_level"} & set(values):
        # The levels are written as logging.<LEVEL>.
        _ensure_config_import(config_path, "import logging", ("MINER_CONFIG",))
    _write_call_keywords(
        config_path,
        lambda tree: _dict_item(_assignment(tree, "MINER_CONFIG"), "logger_settings"),
        rendered,
        "MINER_CONFIG['logger_settings']",
        _logger_settings_positional_fields(),
    )


def _notification_expression(provider, values, existing):
    constructors = {
        "telegram": "Telegram",
        "discord": "Discord",
        "webhook": "Webhook",
        "email": "Email",
        "matrix": "Matrix",
        "pushover": "Pushover",
        "gotify": "Gotify",
        "ntfy": "Ntfy",
    }
    call = (
        existing
        if isinstance(existing, ast.Call)
        else _expression(f"{constructors[provider]}()")
    )
    rendered = {}
    for name, value in values.items():
        if name == "enabled" or value == "":
            continue
        if name == "events":
            rendered[name] = repr(_runtime_notification_events(value))
        else:
            rendered[name] = repr(value)
    _set_call_keywords(call, rendered)
    return call


def _call_argument(call, name, positional=()):
    """The argument a call passes for name, by keyword or position, or None."""
    keyword = _call_keyword(call, name)
    if keyword is not None:
        return keyword.value
    given = tuple(positional)[: len(call.args)]
    if name in given:
        return call.args[given.index(name)]
    return None


def _call_may_supply(call, name):
    """Whether * or ** arguments of the call may pass name."""
    if any(isinstance(argument, ast.Starred) for argument in call.args):
        return True
    for keyword in call.keywords:
        if keyword.arg is None:
            unpacked = _unpacked_dict_keys(keyword.value)
            if unpacked is None or name in unpacked:
                return True
    return False


def _logger_settings_argument(tree, name):
    logger_settings = _dict_item(_assignment(tree, "MINER_CONFIG"), "logger_settings")
    if not isinstance(logger_settings, ast.Call):
        return None
    return _call_argument(logger_settings, name, _logger_settings_positional_fields())


def _is_constructor_call(node, constructor, tree, module):
    """Whether node calls the real constructor, so its signature applies.

    Only the plain name imported from the project module counts: a helper
    with the same name, a qualified name or a name bound some other way may
    take different arguments. Raises ConfigEditError when config.py also
    rebinds the name.
    """
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == constructor
        and _imports_constructor(tree, f"from {module} import {constructor}")
    )


def _imports_constructor(tree, statement):
    """Whether config.py imports this before MINER_CONFIG uses it, and binds
    the name no other way before then (ConfigEditError when it may)."""
    _require_import_unshadowed(tree, statement, ("MINER_CONFIG",))
    return _has_config_import(tree, statement, ("MINER_CONFIG",))


def _require_consistent_email_tls(existing, values):
    """Refuse an Email save that would enable both SSL and STARTTLS.

    Email() raises ValueError for that, which would stop config.py loading.
    A setting the save doesn't change keeps its value in config.py, or the
    constructor default when it isn't given.
    """
    if existing is not None and not {"use_ssl", "starttls"} & set(values):
        return
    final = {}
    for name, default in (("use_ssl", False), ("starttls", True)):
        if name in values:
            final[name] = values[name]
            continue
        node = (
            None
            if existing is None
            else _call_argument(existing, name, NOTIFICATION_POSITIONAL_FIELDS["email"])
        )
        if node is None and existing is not None and _call_may_supply(existing, name):
            node = existing
        if node is None:
            final[name] = default
        elif isinstance(node, ast.Constant):
            final[name] = node.value
        else:
            raise ConfigEditError(
                f"The email notification's {name} in config.py isn't a plain "
                "value, so the dashboard can't tell whether SSL and STARTTLS "
                "would both be on. Edit it in config.py instead."
            )
    if final["use_ssl"] and final["starttls"]:
        raise ConfigEditError("Email SSL and STARTTLS cannot both be enabled.")


def _write_notification(config_path, provider, values):
    # Check before reading the notifier: a LoggerSettings entry or argument
    # the miner doesn't use as written would make the read below, and the
    # decision that there's nothing to change, wrong.
    _require_logger_settings_editable(config_path, {provider})
    tree = ast.parse(_read_config_source(config_path))
    logger_settings = _dict_item(_assignment(tree, "MINER_CONFIG"), "logger_settings")
    if not isinstance(logger_settings, ast.Call):
        raise ConfigEditError(
            "MINER_CONFIG['logger_settings'] must be LoggerSettings(...)."
        )
    existing = _logger_settings_argument(tree, provider)
    if isinstance(existing, ast.Constant) and existing.value is None:
        existing = None
    logger_settings_arguments = {
        "find_call": lambda tree: _dict_item(
            _assignment(tree, "MINER_CONFIG"), "logger_settings"
        ),
        "label": "MINER_CONFIG['logger_settings']",
        "positional": _logger_settings_positional_fields(),
    }
    if values.get("enabled") is False:
        if existing is not None:
            _write_call_keywords(
                config_path, values={provider: "None"}, **logger_settings_arguments
            )
        return
    constructor = provider.title()
    if existing is not None and not _is_constructor_call(
        existing, constructor, tree, f"TwitchChannelPointsMiner.classes.{constructor}"
    ):
        # A variable or helper call: the dashboard can't read its settings,
        # and writing over it would lose them.
        raise ConfigEditError(
            f"The {provider} notification in config.py isn't written as "
            f"{constructor}(...), so the dashboard can't change it. Edit it "
            "in config.py instead."
        )
    if existing is None and values.get("enabled") is not True:
        # Nothing to write, so nothing that could fail to load.
        return
    if provider == "email":
        _require_consistent_email_tls(existing, values)
    if existing is None:
        _ensure_config_import(
            config_path,
            f"from TwitchChannelPointsMiner.classes.{constructor} import {constructor}",
            ("MINER_CONFIG",),
        )
        rendered = ast.unparse(_notification_expression(provider, values, None))
        _write_call_keywords(
            config_path, values={provider: rendered}, **logger_settings_arguments
        )
        return
    rendered_values = {}
    for name, value in values.items():
        if name == "enabled" or value == "":
            continue
        rendered_values[name] = (
            repr(_runtime_notification_events(value))
            if name == "events"
            else repr(value)
        )
    _write_call_keywords(
        config_path,
        lambda tree: _logger_settings_argument(tree, provider),
        rendered_values,
        f"The {provider} notification settings",
        NOTIFICATION_POSITIONAL_FIELDS[provider],
    )


def _import_bindings(node):
    """(level, module, imported name, bound name) for each name node binds."""
    if isinstance(node, ast.ImportFrom):
        return {
            (node.level, node.module, alias.name, alias.asname or alias.name)
            for alias in node.names
        }
    if isinstance(node, ast.Import):
        return {
            (0, None, alias.name, alias.asname or alias.name.split(".")[0])
            for alias in node.names
        }
    return set()


def _assigns_to(node, names):
    targets = node.targets if isinstance(node, ast.Assign) else []
    if isinstance(node, ast.AnnAssign):
        targets = [node.target]
    return any(
        isinstance(target, ast.Name) and target.id in names for target in targets
    )


def _first_use(tree, name, used_in):
    """Index of the first top-level statement that reads name or that an edit
    will write it into (an assignment to one of used_in)."""
    for index, node in enumerate(tree.body):
        if _assigns_to(node, used_in) or any(
            isinstance(child, ast.Name) and child.id == name for child in ast.walk(node)
        ):
            return index
    return len(tree.body)


def _has_config_import(tree, statement, used_in=()):
    """Whether every name statement binds is already imported in time.

    Read from the parsed source, so a commented-out copy of the statement
    doesn't count. An import counts only above the first statement that uses
    the name; one further down runs too late.
    """
    for binding in _import_bindings(ast.parse(statement).body[0]):
        level, module, _, bound = binding
        above = tree.body[: _first_use(tree, bound, used_in)]
        present = set()
        for node in above:
            present |= _import_bindings(node)
        if binding not in present and (level, module, "*", "*") not in present:
            return False
    return True


def _require_unshadowed(tree, expected, used_in):
    """Refuse an edit that writes a reference to a name config.py may bind.

    expected maps each bound name to the import binding (see import_binding)
    the written reference relies on. A name the module also binds another
    way (logging = ..., an alias, a def...) may not be that import where the
    edit writes it, and adding the import could replace the config's own
    value. The edit writes into a top-level assignment to one of used_in, so
    only module-level bindings up to that statement can shadow it; a
    function's own `import logging` or a parameter named logging can't.
    """
    edited = next(
        (index for index, node in enumerate(tree.body) if _assigns_to(node, used_in)),
        len(tree.body),
    )
    rebound = rebound_names(
        ast.Module(body=tree.body[: edited + 1], type_ignores=[]),
        expected,
        module_scope=True,
    )
    for bound in expected:
        if bound in rebound:
            raise ConfigEditError(
                f"config.py may bind {bound} itself (an assignment, another "
                f"import or a wildcard import), so the dashboard can't safely "
                f"write a {bound} reference. Edit it in config.py instead."
            )


def _require_import_unshadowed(tree, statement, used_in):
    requested = ast.parse(statement).body[0]
    _require_unshadowed(
        tree,
        {
            binding[3]: binding
            for binding in (
                import_binding(requested, alias) for alias in requested.names
            )
        },
        used_in,
    )


def _require_builtin_unshadowed(config_path, name, used_in):
    """Refuse writing a builtin's name that config.py may bind to something else."""
    _require_unshadowed(
        ast.parse(_read_config_source(config_path)),
        {name: (0, "builtins", name, name)},
        used_in,
    )


def _with_config_import(encoded, statement, used_in=()):
    """Add statement to config.py unless its names are already imported.

    used_in names the top-level assignments the caller's edit writes the
    imported names into, when that edit isn't in encoded yet.
    """
    try:
        tree = ast.parse(encoded)
    except (SyntaxError, ValueError) as error:
        raise ConfigEditError(
            f"Refusing to edit a configuration that does not parse: {error}"
        ) from error
    _require_import_unshadowed(tree, statement, used_in)
    if _has_config_import(tree, statement, used_in):
        return encoded
    # A BOM must stay the file's first bytes, and ast columns don't count it,
    # so the import is placed in the file without it and the BOM put back.
    bom = codecs.BOM_UTF8 if encoded.startswith(codecs.BOM_UTF8) else b""
    encoded = encoded[len(bom) :]
    # Below the shebang, encoding declaration, docstring and __future__
    # imports, which must stay first, and above every other statement.
    line, col_offset = module_header_end(encoded.decode("utf-8"), tree)
    newline = _newline(encoded).encode("utf-8")
    inserted = statement.encode("utf-8") + newline
    # bytes.splitlines() breaks lines exactly where the tokenizer does, and
    # ast columns are UTF-8 byte offsets.
    lines = encoded.splitlines(keepends=True)
    if col_offset:
        # The first statement shares the header's last line, after a `;`.
        lines[line] = lines[line][:col_offset] + inserted + lines[line][col_offset:]
        return bom + b"".join(lines)
    if line and not lines[line - 1].endswith((b"\n", b"\r")):
        lines[line - 1] += newline
    lines.insert(line, inserted)
    return bom + b"".join(lines)


def _ensure_config_import(config_path, statement, used_in=()):
    path = Path(config_path)
    # Read bytes, so adding an import doesn't rewrite the file's line endings.
    encoded = _read_config_bytes(path)
    updated = _with_config_import(encoded, statement, used_in)
    if updated != encoded:
        # The placement follows physical lines, so a header continued with a
        # backslash can still get a misplaced import. Refuse it unsaved.
        _require_parses(updated)
        _store_config_bytes(path, updated)


def _is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
    )


def _validate_streamer_settings(settings, partial_filter=False, inherit=False):
    """Check submitted settings. With partial_filter, a bet filter may give
    only the parts that change (update_streamer merges in the rest). With
    inherit, a bet field of BET_INHERITABLE_FIELDS may be None, which hands
    it back to streamer_settings."""
    if not isinstance(settings, dict) or set(settings) - STREAMER_SETTING_NAMES:
        raise ConfigEditError("Unsupported per-streamer setting.")
    if not _exact_numbers(settings):
        # The dashboard would show it rounded, and write that back.
        raise ConfigEditError(
            f"Whole numbers in the streamer settings can be at most "
            f"{MAX_SAFE_INTEGER}."
        )
    for name in STREAMER_BOOLEAN_SETTINGS:
        if name in settings and not isinstance(settings[name], bool):
            raise ConfigEditError(f"{name} must be true or false.")
    if "streak_only" in settings:
        streak_only = settings["streak_only"]
        if not isinstance(streak_only, bool) and (
            not isinstance(streak_only, int) or streak_only <= 0
        ):
            raise ConfigEditError(
                "streak_only must be true, false, or a positive integer "
                "number of minutes."
            )
    if "chat" in settings and (
        not isinstance(settings["chat"], str) or settings["chat"] not in CHAT_PRESENCES
    ):
        raise ConfigEditError("Invalid chat presence.")
    points_limit = settings.get("points_limit")
    if points_limit is not None and (not _is_integer(points_limit) or points_limit < 0):
        raise ConfigEditError("Points limit must be a non-negative integer or null.")
    if "gift_sub_message" in settings:
        _validate_gift_sub_message(settings["gift_sub_message"])
    if "bet" in settings:
        _validate_bet_settings(settings["bet"], partial_filter, inherit)


def _validate_gift_sub_message(message):
    if not isinstance(message, str) or not message.strip():
        raise ConfigEditError("The gift sub message can't be empty.")
    if len(message) > MAX_GIFT_SUB_MESSAGE_LENGTH:
        raise ConfigEditError(
            "The gift sub message can be at most "
            f"{MAX_GIFT_SUB_MESSAGE_LENGTH} characters."
        )
    if not _single_line(message):
        raise ConfigEditError(
            "The gift sub message must be a single line without control " "characters."
        )
    if not _fillable_gift_sub_message(message):
        # format_gift_sub_message() would send the default message instead.
        raise ConfigEditError(
            "The gift sub message has a { or } the miner can't fill. Use "
            "{gifter}, {channel} or {tier}, and {{ or }} for a brace."
        )


class _SamplePlaceholders(dict):
    # As Chat._KeepUnknownPlaceholders: an unknown {name} stays as typed.
    def __missing__(self, key):
        return "{" + key + "}"


def _fillable_gift_sub_message(message):
    """Whether Chat.format_gift_sub_message() fills the template rather than
    falling back to the default: only plain {name} placeholders, which it
    fills with text whatever the gifter's name."""
    try:
        fields = list(string.Formatter().parse(message))
        for _literal, name, spec, _conversion in fields:
            if name is None:
                continue
            if not name.isidentifier() or "{" in (spec or ""):
                return False
            # A width or precision past a chat message's length only pads
            # or cuts, and a huge one would build a huge string.
            if any(
                int(number) > MAX_GIFT_SUB_MESSAGE_LENGTH
                for number in re.findall(r"\d+", spec or "")
            ):
                return False
        message.format_map(
            _SamplePlaceholders(gifter="gifter", channel="channel", tier="Tier 1")
        )
    except Exception:
        return False
    return True


def _exact_numbers(value):
    """Whether every integer in value is one JavaScript holds exactly."""
    if isinstance(value, dict):
        return all(_exact_numbers(item) for item in value.values())
    return _exact_in_javascript(value) or isinstance(value, bool)


def _single_line(message):
    return not any(
        ord(character) < 32 or 0x7F <= ord(character) <= 0x9F for character in message
    ) and not ("\u2028" in message or "\u2029" in message)


def _validate_bet_settings(bet, partial_filter=False, inherit=False):
    """Check the submitted bet fields on their own; _validate_bet_combination
    checks them against the rest of the streamer's bet. With inherit, a
    field of BET_INHERITABLE_FIELDS may be None."""
    if not isinstance(bet, dict) or set(bet) - BET_SETTING_NAMES:
        raise ConfigEditError("Unsupported bet setting.")
    if inherit:
        bet = {
            field: value
            for field, value in bet.items()
            if not (value is None and field in BET_INHERITABLE_FIELDS)
        }
    for name, (_enum_name, members) in BET_ENUM_FIELDS.items():
        if name in bet and (not isinstance(bet[name], str) or bet[name] not in members):
            raise ConfigEditError(f"Invalid bet {name.replace('_', ' ')}.")
    for name in ("percentage", "percentage_gap"):
        if name in bet and (not _is_integer(bet[name]) or not 0 <= bet[name] <= 100):
            raise ConfigEditError(
                f"The bet {name.replace('_', ' ')} must be a whole number "
                "from 0 to 100."
            )
    for name in ("max_points", "minimum_points"):
        if name in bet and (not _is_integer(bet[name]) or bet[name] < 0):
            raise ConfigEditError(
                f"The bet {name.replace('_', ' ')} must be a non-negative "
                "whole number."
            )
    if "stealth_mode" in bet and not isinstance(bet["stealth_mode"], bool):
        raise ConfigEditError("stealth_mode must be true or false.")
    if "delay" in bet and (not _is_number(bet["delay"]) or bet["delay"] < 0):
        raise ConfigEditError("The bet delay must be a non-negative number.")
    if "filter_condition" in bet:
        condition = bet["filter_condition"]
        if condition is None:
            return
        parts = set(condition) if isinstance(condition, dict) else None
        if parts is None or (
            parts != set(FILTER_CONDITION_FIELDS)
            and not (partial_filter and parts and parts < set(FILTER_CONDITION_FIELDS))
        ):
            raise ConfigEditError(
                "The bet filter needs by, where and value, or null for none."
            )
        if "by" in condition and (
            not isinstance(condition["by"], str)
            or condition["by"] not in FILTER_OUTCOME_KEYS
        ):
            raise ConfigEditError("Invalid bet filter value to compare.")
        if "where" in condition and (
            not isinstance(condition["where"], str)
            or condition["where"] not in FILTER_CONDITIONS
        ):
            raise ConfigEditError("Invalid bet filter comparison.")
        if "value" in condition and not _is_number(condition["value"]):
            raise ConfigEditError("The bet filter value must be a number.")


def _validate_bet_combination(
    bet, submitted, inherited_bet, defaults_unknown=(), unknown=()
):
    """Check the submitted bet fields against the streamer's whole bet, bet
    (as it is now).

    inherited_bet is the bet streamer_settings gives (the streamer's fields
    of None take theirs), and defaults_unknown the global defaults the
    dashboard can't read ("bet.<field>"). unknown are the streamer's settings
    the dashboard can't read, whose value in bet is only a stand-in. A
    submitted None (BET_INHERITABLE_FIELDS) is checked as the value
    streamer_settings gives.
    """
    handed_back = {
        field
        for field, value in submitted.items()
        if value is None and field in BET_INHERITABLE_FIELDS
    }
    bet = {
        **bet,
        **submitted,
        **{field: inherited_bet.get(field) for field in handed_back},
    }
    # What can't be read once the change is made.
    unknown = (set(unknown) - {f"bet.{field}" for field in submitted}) | {
        f"bet.{field}" for field in handed_back if f"bet.{field}" in defaults_unknown
    }
    for given, needed in (("delay", "delay_mode"), ("delay_mode", "delay")):
        if (
            given in submitted
            and needed not in submitted
            and f"bet.{needed}" in unknown
            and (given == "delay" or submitted[given] == "PERCENTAGE")
        ):
            # Whether the delay fits depends on the mode, which the
            # dashboard can't read.
            raise ConfigEditError(
                f"The bet {needed.replace('_', ' ')} in config.py isn't a "
                f"plain value, so choose it too when changing the "
                f"{given.replace('_', ' ')}."
            )
    if "delay" in submitted or "delay_mode" in submitted:
        mode_unknown = "bet.delay_mode" in unknown
        delay_unknown = "bet.delay" in unknown
        share = not delay_unknown and 0 <= bet.get("delay", 0) <= 1
        if (mode_unknown or bet.get("delay_mode") == "PERCENTAGE") and not share:
            unread = (
                "delay" if delay_unknown else "delay_mode" if mode_unknown else None
            )
            other = "delay mode" if unread == "delay" else "delay"
            if unread in handed_back:
                # handed_back holds field names only, so unread isn't None.
                unread = cast(str, unread)
                # Handed back to streamer_settings, which the dashboard
                # can't read there.
                raise ConfigEditError(
                    f"The global bet {unread.replace('_', ' ')} in "
                    "streamer_settings in config.py isn't a plain value, so "
                    f"it can't be checked against the {other}. Choose a "
                    f"{unread.replace('_', ' ')} for this streamer instead."
                )
            if unread is not None:
                raise ConfigEditError(
                    f"The bet {unread.replace('_', ' ')} in config.py isn't a "
                    f"plain value, so choose it too when changing the {other}."
                )
            raise ConfigEditError(
                "With the PERCENTAGE delay mode, the delay is the share of the "
                "prediction window to wait, from 0 to 1."
            )
    if (
        "filter_condition" in submitted
        and submitted["filter_condition"] is None
        and (
            inherited_bet.get("filter_condition") is not None
            or "bet.filter_condition" in defaults_unknown
        )
    ):
        # A None filter inherits the global default's (copy_values_if_none),
        # so it can't turn that one off.
        raise ConfigEditError(
            "The bet filter can't be turned off for one streamer while the "
            "global streamer_settings in config.py sets one. Change that "
            "filter instead."
        )


def _merged_filter(settings, streamer):
    """settings with a bet filter that gives only the parts that change
    completed from the streamer's filter in config.py now, so a part the
    user left alone keeps what config.py says even if it changed since the
    dialog opened."""
    condition = (settings.get("bet") or {}).get("filter_condition")
    if not isinstance(condition, dict) or set(condition) == set(
        FILTER_CONDITION_FIELDS
    ):
        return settings
    current = streamer["settings"]["bet"]["filter_condition"]
    if not isinstance(current, dict) or "bet.filter_condition" in streamer.get(
        "unknown", ()
    ):
        raise ConfigEditError(
            "The bet filter in config.py is off now, or can't be read, so "
            "the change can't be applied to it. Close the dialog and open it "
            "again."
        )
    return {
        **settings,
        "bet": {**settings["bet"], "filter_condition": {**current, **condition}},
    }


def _valid_managed_category(value):
    return (
        isinstance(value, str)
        and 1 <= len(value.strip()) <= 300
        and not any(character in value for character in "\r\n\x00")
    )


def _require_reorder_is_permutation(new_order, current_names, item_label):
    if sorted(map(str.lower, new_order)) != sorted(map(str.lower, current_names)):
        raise ConfigEditError(
            f"{item_label} order must contain every configured {item_label.lower()}."
        )


def _runtime_notification_events(values):
    from TwitchChannelPointsMiner.classes.Settings import Events

    if not isinstance(values, (list, tuple)):
        raise ConfigEditError("events must be a list of valid event names.")
    normalized = []
    for value in values:
        if isinstance(value, Events):
            normalized.append(str(value))
            continue
        if not isinstance(value, str):
            raise ConfigEditError("events must be a list of valid event names.")
        name = value.removeprefix("Events.")
        try:
            normalized.append(str(Events[name]))
        except KeyError as error:
            raise ConfigEditError(f"Unknown notification event: {value}.") from error
    return normalized


def update_managed_web_config(
    config_path: str | os.PathLike[str], payload: object
) -> ManagedWebConfig:
    """Apply one Config tab action to config.py.

    ``payload`` is the request's JSON, expected to follow
    config_types.ConfigUpdatePayload; anything else is refused.

    A pending web-config.json migration runs first, as its own write: when
    the action is then refused, config.py keeps the migrated settings (and
    web-config.json is gone), but nothing of the action is written.
    """
    with CONFIG_FILE_MUTEX:
        migrate_web_config(config_path)
        # One write for the whole action, so a refused part leaves config.py
        # exactly as it was after the migration.
        with _config_edit(config_path):
            return _update_managed_web_config(config_path, payload)


def _update_managed_web_config(config_path, payload, migrating=False):
    if not isinstance(payload, dict):
        raise ConfigEditError("The configuration update must be a JSON object.")
    action = payload.get("action")
    if not isinstance(action, str):
        # Unhashable values would fail the set lookups below.
        raise ConfigEditError("Unsupported configuration action.")
    current = read_managed_web_config(config_path)

    if action in {"add", "remove"}:
        kind = payload.get("kind")
        raw_value = payload.get("value")
        value = raw_value.strip() if isinstance(raw_value, str) else ""
        if action == "add":
            valid = (
                STREAMER_RE.fullmatch(value) is not None
                if kind == "streamers"
                else _valid_managed_category(value) if kind == "categories" else False
            )
        else:
            valid = (
                bool(value)
                and isinstance(kind, str)
                and kind in {"streamers", "categories"}
            )
        if not valid:
            raise ConfigEditError("Invalid streamer username or category value.")
        items = list(current[kind])
        names = [item["username"] if kind == "streamers" else item for item in items]
        matching = {name.lower() for name in names}
        if action == "add":
            if value.lower() in matching:
                raise ConfigEditError(f"{value} is already configured.")
            items.append(
                {
                    "username": value,
                    "settings": dict(current["streamer_defaults"]),
                }
                if kind == "streamers"
                else value
            )
        else:
            if value.lower() not in matching:
                raise ConfigEditError(f"{value} is not configured.")
            items = [
                item
                for item in items
                if (item["username"] if kind == "streamers" else item).lower()
                != value.lower()
            ]
        if kind == "categories":
            _write_config_categories(config_path, items)
        else:
            _write_streamers(config_path, items)
    elif action == "reorder_categories":
        categories = payload.get("categories")
        if not isinstance(categories, list) or any(
            not _valid_managed_category(item) for item in categories
        ):
            raise ConfigEditError("Invalid category order.")
        _require_reorder_is_permutation(categories, current["categories"], "Category")
        _write_config_categories(config_path, categories)
    elif action == "reorder_streamers":
        usernames = payload.get("usernames")
        if not isinstance(usernames, list) or any(
            not isinstance(item, str) for item in usernames
        ):
            raise ConfigEditError("Invalid streamer order.")
        current_usernames = [item["username"] for item in current["streamers"]]
        _require_reorder_is_permutation(usernames, current_usernames, "Streamer")
        by_username = {
            item["username"].lower(): item["username"] for item in current["streamers"]
        }
        reordered = [
            {"username": by_username[username.lower()]} for username in usernames
        ]
        _write_streamers(config_path, reordered)
    elif action == "update_streamer":
        username = str(payload.get("username", "")).lower().strip()
        settings = payload.get("settings")
        _validate_streamer_settings(settings, partial_filter=True, inherit=True)
        # _validate_streamer_settings refused anything but a dict.
        settings = cast("dict[str, Any]", settings)
        _require_streamers_readable(ast.parse(_read_config_bytes(config_path)))
        unknown = _require_editable_settings(config_path, username, settings)
        defaults_unknown = set(current.get("streamer_defaults_unknown", ()))
        if (
            "points_limit" in settings
            and settings["points_limit"] is None
            and (
                current["streamer_defaults"]["points_limit"] is not None
                or "points_limit" in defaults_unknown
            )
        ):
            # A None limit inherits the global one, so it can't remove that.
            raise ConfigEditError(
                "The points limit can't be removed for one streamer while the "
                "global streamer_settings in config.py sets one. Change that "
                "limit instead."
            )
        streamers = list(current["streamers"])
        for streamer in streamers:
            if streamer["username"].lower() == username:
                settings = _merged_filter(settings, streamer)
                if "bet" in settings:
                    _validate_bet_combination(
                        streamer["settings"]["bet"],
                        settings["bet"],
                        current["streamer_defaults"]["bet"],
                        defaults_unknown,
                        streamer.get("unknown", ()),
                    )
                # Only the submitted bet fields: _write_streamers compares
                # each the streamer sets itself with what it has now, and
                # writes each it inherits (pin_bet).
                streamer["settings"].update(settings)
                break
        else:
            raise ConfigEditError("Streamer is not configured.")
        _write_streamers(
            config_path,
            streamers,
            username,
            always_write={username: unknown},
            pin_bet={username: set(settings.get("bet") or ())},
        )
    elif action == "update_category":
        values = payload.get("values") or {}
        allowed = {"limit", "sort", "refresh_interval_hours", "drops_enabled"}
        if not isinstance(values, dict) or set(values) - allowed:
            raise ConfigEditError("Unsupported category setting.")
        if "limit" in values and (
            not isinstance(values["limit"], int)
            or isinstance(values["limit"], bool)
            or not 1 <= values["limit"] <= 100
        ):
            raise ConfigEditError("Category limit must be between 1 and 100.")
        if "sort" in values and (
            not isinstance(values["sort"], str) or values["sort"] not in CATEGORY_SORTS
        ):
            raise ConfigEditError("Invalid category sort.")
        if "refresh_interval_hours" in values and (
            not isinstance(values["refresh_interval_hours"], (int, float))
            or isinstance(values["refresh_interval_hours"], bool)
            or not 0 <= values["refresh_interval_hours"] <= 168
        ):
            raise ConfigEditError("Refresh interval must be between 0 and 168 hours.")
        if "drops_enabled" in values and not isinstance(values["drops_enabled"], bool):
            raise ConfigEditError("Drops-only behavior must be true or false.")
        mapping = {
            "limit": "category_limit",
            "sort": "category_sort",
            "refresh_interval_hours": "category_refresh_interval_hours",
            "drops_enabled": "category_drops_enabled",
        }
        rendered = {
            mapping[name]: (f"CategorySort.{value}" if name == "sort" else repr(value))
            for name, value in values.items()
        }
        if "sort" in values:
            _ensure_config_import(
                config_path,
                "from TwitchChannelPointsMiner.classes.Settings import CategorySort",
                ("MINE_CONFIG",),
            )
        _set_dict_items(config_path, "MINE_CONFIG", rendered)
    elif action == "update_sources":
        if migrating:
            _migrate_legacy_sources(config_path, payload)
        else:
            _update_sources(config_path, payload)
    elif action == "update_logging":
        values = payload.get("values") or {}
        allowed = {"console_level", "file_level", "daily_report", "daily_report_time"}
        if not isinstance(values, dict) or set(values) - allowed:
            raise ConfigEditError("Unsupported logging setting.")
        for name in ("console_level", "file_level"):
            if name in values and (
                not isinstance(values[name], str) or values[name] not in LOG_LEVELS
            ):
                raise ConfigEditError("Invalid logging level.")
        if "daily_report" in values and not isinstance(values["daily_report"], bool):
            raise ConfigEditError("Daily report must be true or false.")
        if "daily_report_time" in values and not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", str(values["daily_report_time"])
        ):
            raise ConfigEditError("Daily report time must use HH:MM.")
        _write_logger_settings(config_path, values)
    elif action == "update_updates":
        values = payload.get("values") or {}
        _validate_update_settings(values)
        miner_values = {}
        if "enabled" in values:
            miner_values["update_check"] = repr(values["enabled"])
        if values.get("startup_only") is True:
            _require_builtin_unshadowed(config_path, "float", ("MINER_CONFIG",))
            miner_values["update_check_interval_hours"] = 'float("inf")'
        elif "interval_hours" in values:
            miner_values["update_check_interval_hours"] = repr(values["interval_hours"])
        _set_dict_items(config_path, "MINER_CONFIG", miner_values)
    elif action == "update_login":
        values = payload.get("values") or {}
        if not isinstance(values, dict) or set(values) - {"android"}:
            raise ConfigEditError("Unsupported login setting.")
        if "android" in values:
            if not isinstance(values["android"], bool):
                raise ConfigEditError("android must be true or false.")
            _set_dict_items(
                config_path,
                "MINER_CONFIG",
                {"android_login": repr(values["android"])},
            )
    elif action == "update_history":
        values = payload.get("values") or {}
        if not isinstance(values, dict) or set(values) - {
            "retention_days",
            "import_analytics",
        }:
            raise ConfigEditError("Unsupported History setting.")
        rendered = {}
        if "retention_days" in values:
            days = values["retention_days"]
            if (
                not isinstance(days, int)
                or isinstance(days, bool)
                or not 0 <= days <= HISTORY_RETENTION_MAX_DAYS
            ):
                raise ConfigEditError(
                    "History retention must be a whole number of days from 0 "
                    f"to {HISTORY_RETENTION_MAX_DAYS}."
                )
            rendered["history_retention_days"] = repr(days)
        if "import_analytics" in values:
            if not isinstance(values["import_analytics"], bool):
                raise ConfigEditError("import_analytics must be true or false.")
            rendered["history_import_analytics"] = repr(values["import_analytics"])
        _set_dict_items(config_path, "ANALYTICS_CONFIG", rendered)
    elif action == "update_notification":
        provider = payload.get("provider")
        schema = (
            # Any string: .get gives None for one that isn't a provider.
            NOTIFICATION_SCHEMAS.get(cast(NotificationProvider, provider))
            if isinstance(provider, str)
            else None
        )
        values = payload.get("values") or {}
        if schema is None or not isinstance(values, dict):
            raise ConfigEditError("Invalid notification provider.")
        # A key of NOTIFICATION_SCHEMAS, since its schema was found.
        provider = cast(NotificationProvider, provider)
        values = dict(values)
        allowed = {"enabled", *schema["fields"], *schema["secrets"]}
        if set(values) - allowed or (
            "enabled" in values and not isinstance(values["enabled"], bool)
        ):
            raise ConfigEditError("Unsupported notification setting.")
        for list_name in ("events", "recipients", "tags"):
            if list_name in values and (
                not isinstance(values[list_name], list)
                or any(not isinstance(item, str) for item in values[list_name])
            ):
                raise ConfigEditError(f"{list_name} must be a list of strings.")
        if "events" in values:
            _runtime_notification_events(values["events"])
        for number_name in ("chat_id", "message_thread_id", "port", "priority"):
            if values.get(number_name) == "":
                if number_name == "message_thread_id":
                    values[number_name] = None
                else:
                    values.pop(number_name)
                continue
            if number_name in values:
                if number_name == "message_thread_id" and values[number_name] is None:
                    continue
                if not isinstance(values[number_name], int) or isinstance(
                    values[number_name], bool
                ):
                    raise ConfigEditError(f"{number_name} must be an integer.")
        for bool_name in NOTIFICATION_BOOL_FIELDS:
            if bool_name in values and not isinstance(values[bool_name], bool):
                raise ConfigEditError(f"{bool_name} must be true or false.")
        list_fields = {"events", "recipients", "tags"}
        number_fields = {"chat_id", "message_thread_id", "port", "priority"}
        bool_fields = set(NOTIFICATION_BOOL_FIELDS)
        text_fields = set(schema["fields"]) - list_fields - number_fields - bool_fields
        for text_name in text_fields | set(schema["secrets"]):
            if text_name in values and not isinstance(values[text_name], str):
                raise ConfigEditError(f"{text_name} must be a string.")
        for text_name in text_fields:
            if values.get(text_name) == "":
                values.pop(text_name)
        if "method" in values and values["method"].upper() not in {"GET", "POST"}:
            raise ConfigEditError("Webhook method must be GET or POST.")
        if values.get("use_ssl") is True and values.get("starttls") is True:
            raise ConfigEditError("Email SSL and STARTTLS cannot both be enabled.")
        if values.get("enabled") is True:
            state = current["notifications"][provider]
            available = {
                name
                for name, value in {**state["fields"], **values}.items()
                if value not in (None, "", [])
            }
            available.update(
                name for name, configured in state["secrets"].items() if configured
            )
            available.update(
                name
                for name in schema["secrets"]
                if isinstance(values.get(name), str) and values[name]
            )
            # An empty list is still an argument the constructor accepts.
            given = available | {
                name
                for name, value in {**state["fields"], **values}.items()
                if isinstance(value, list)
            }
            missing = sorted(
                (NOTIFICATION_REQUIRED[provider] - available)
                | (NOTIFICATION_CONSTRUCTOR_REQUIRED[provider] - given)
            )
            if missing:
                raise ConfigEditError(f"{provider} requires: {', '.join(missing)}.")
        _write_notification(config_path, provider, values)
    else:
        raise ConfigEditError("Unsupported configuration action.")

    return read_managed_web_config(config_path)


def _validate_update_settings(values):
    allowed = {"enabled", "interval_hours", "startup_only"}
    if not isinstance(values, dict) or set(values) - allowed:
        raise ConfigEditError("Unsupported update-check setting.")
    for name in ("enabled", "startup_only"):
        if name in values and not isinstance(values[name], bool):
            raise ConfigEditError(f"{name} must be true or false.")
    if (
        values.get("startup_only") is not True
        and "interval_hours" in values
        and (
            not isinstance(values["interval_hours"], int)
            or isinstance(values["interval_hours"], bool)
            or values["interval_hours"] < 3
        )
    ):
        raise ConfigEditError(
            "Update-check interval must be a whole number of at least 3 hours."
        )
