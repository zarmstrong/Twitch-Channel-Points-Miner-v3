"""Typed contracts for the settings the dashboard's Config tab manages.

These describe the JSON-shaped data that crosses the boundary between
``config_editor.py`` (which reads and edits ``config.py``), the dashboard
routes in ``classes/AnalyticsServer.py`` and ``assets/script.js``, and the
config loader in ``runner.py``. They are for type checkers and readers only:
nothing here validates at runtime. Data from the dashboard or from an old
web-config.json file is untrusted JSON, and ``config_editor.py`` still checks
it before using it.

``tests/test_config_types.py`` compares these shapes with what the code
produces and reads, so a key added on one side only fails a test, and checks
the values ``read_managed_web_config`` returns against the field types.
"""

from typing import Any, Literal, Required, TypedDict

# A value read from config.py by ``config_editor._simple_value`` without
# running the file, so it is whatever the user wrote there: a constant (of
# any type), a list, a dict, an attribute's name as a string (``logging.INFO``
# reads as "INFO"), a dict with "__call__" (the name), "__args__" and the
# keyword arguments for a call such as ``float("inf")``, or None for an
# expression the reader can't evaluate, such as a variable. Each field using
# it names the type the miner usually gets there; the dashboard checks the
# value before using it.
ConfigLiteral = Any

# The Config tab's stream sources (config_editor.SOURCE_NAMES).
SourceName = Literal[
    "streamers", "followers", "categories", "badges", "wildcard_categories"
]

# The notifiers the Config tab can edit (config_editor.NOTIFICATION_SCHEMAS).
NotificationProvider = Literal[
    "telegram", "discord", "webhook", "email", "matrix", "pushover", "gotify", "ntfy"
]

# Every action config_editor.update_managed_web_config accepts.
ConfigAction = Literal[
    "add",
    "remove",
    "reorder_categories",
    "reorder_streamers",
    "update_streamer",
    "update_category",
    "update_sources",
    "update_logging",
    "update_updates",
    "update_login",
    "update_history",
    "update_notification",
]


class ManagedStreamer(TypedDict):
    """One entry of ``ManagedWebConfig["streamers"]``."""

    username: str
    # The streamer's effective StreamerSettings by name, including a nested
    # "bet" dict. Open-ended: it follows STREAMER_SETTING_DEFAULTS, and the
    # values are read from config.py (see ConfigLiteral).
    settings: dict[str, Any]
    # Setting names the dashboard can't read (shown as unknown).
    unknown: list[str]
    # Setting names the dashboard can't change (refused on save).
    locked: list[str]
    # "bet.<field>" names the entry leaves to streamer_settings.
    inherited: list[str]


class ManagedCategorySettings(TypedDict):
    """``ManagedWebConfig["category"]``: MINE_CONFIG's category settings,
    as read from config.py (the miner's default when a key is missing)."""

    limit: ConfigLiteral  # usually an int
    sort: ConfigLiteral  # usually a CategorySort name (str)
    refresh_interval_hours: ConfigLiteral  # usually an int or float
    drops_enabled: ConfigLiteral  # usually a bool


class ManagedLoggingSettings(TypedDict):
    """``ManagedWebConfig["logging"]``: LoggerSettings values, as read from
    config.py (the default when an argument is missing)."""

    console_level: ConfigLiteral  # usually a level name (str) or number (int)
    file_level: ConfigLiteral  # usually a level name (str) or number (int)
    daily_report: ConfigLiteral  # usually a bool
    daily_report_time: ConfigLiteral  # usually "HH:MM" (str)


class ManagedUpdateSettings(TypedDict):
    """``ManagedWebConfig["updates"]``: the release check."""

    enabled: ConfigLiteral  # usually a bool
    # Usually an int or float; 24 when startup_only is True.
    interval_hours: ConfigLiteral
    # Whether the interval is float("inf") (or "inf"): check at startup only.
    startup_only: bool


class ManagedLoginSettings(TypedDict):
    """``ManagedWebConfig["login"]``."""

    android: bool


class ManagedHistorySettings(TypedDict):
    """``ManagedWebConfig["history"]``. None is a value the dashboard can't
    evaluate (or no environment override)."""

    retention_days: int | None
    import_analytics: bool | None
    retention_env_override: int | None
    retention_env_ignored: bool
    retention_max_days: int


class ManagedNotification(TypedDict):
    """One value of ``ManagedWebConfig["notifications"]``.

    Secrets are never sent to the dashboard, only whether each one is set.
    """

    enabled: bool
    # Non-secret constructor arguments, by NOTIFICATION_SCHEMAS "fields" name,
    # as read from config.py (or NOTIFICATION_FIELD_DEFAULTS).
    fields: dict[str, ConfigLiteral]
    # Whether each secret in NOTIFICATION_SCHEMAS "secrets" is set.
    secrets: dict[str, bool]
    test_available: bool


class NotificationSchema(TypedDict):
    """One value of config_editor.NOTIFICATION_SCHEMAS: tuples of names
    (lists once sent as JSON)."""

    fields: tuple[str, ...]
    secrets: tuple[str, ...]


class ManagedWebConfig(TypedDict):
    """The Config tab's view of config.py.

    Produced by ``config_editor.read_managed_web_config`` (and returned by
    ``update_managed_web_config`` after each action). Consumed by the
    dashboard's ``/config`` route in ``classes/AnalyticsServer.py``, which
    sends it as JSON to ``assets/script.js``, and by the editor itself. The
    route adds a ``request`` key (the outcome of a tracked save) when the
    reload names a request id; that key is not part of this shape.
    """

    streamers: list[ManagedStreamer]
    # The effective streamer_settings every entry inherits (open-ended).
    streamer_defaults: dict[str, Any]
    streamer_defaults_unknown: list[str]
    categories: list[str]
    category: ManagedCategorySettings
    sources: dict[SourceName, bool]
    source_order: list[SourceName]
    sources_editable: bool
    locked_sources: list[SourceName]
    followers_without_watch_streaks: bool
    category_drops_override_streamers: bool
    wildcard_quests: bool
    # False: config.py sets wildcard_quests in a way the dashboard can't
    # read or change, so its checkbox is read-only and a save leaves it out.
    wildcard_quests_editable: bool
    logging: ManagedLoggingSettings
    updates: ManagedUpdateSettings
    login: ManagedLoginSettings
    history: ManagedHistorySettings
    notifications: dict[NotificationProvider, ManagedNotification]
    notification_schemas: dict[NotificationProvider, NotificationSchema]
    notification_event_options: list[str]


class ConfigUpdatePayload(TypedDict, total=False):
    """One Config tab action, the JSON body of a POST to ``/config``.

    Sent by ``assets/script.js`` (and built by ``migrate_web_config``) and
    consumed by ``config_editor.update_managed_web_config``. Which keys an
    action uses depends on ``action``. This is the shape the dashboard is
    expected to send, not a guarantee: the HTTP layer passes whatever JSON
    arrived, so the editor validates every key before using it.
    """

    action: Required[ConfigAction]
    # add / remove
    kind: Literal["streamers", "categories"]
    value: str
    # reorder_categories / reorder_streamers
    categories: list[str]
    usernames: list[str]
    # update_streamer: changed settings only (open-ended, like
    # ManagedStreamer["settings"]).
    username: str
    settings: dict[str, Any]
    # update_category, update_sources, update_logging, update_updates,
    # update_login, update_history and update_notification (open-ended, per
    # action).
    values: dict[str, Any]
    # update_sources
    order: list[SourceName]
    category_drops_override_streamers: bool
    wildcard_quests: bool
    # update_notification
    provider: NotificationProvider


class WebOverrideNotification(TypedDict, total=False):
    """One value of ``WebOverrides["notifications"]``."""

    enabled: bool
    fields: dict[str, Any]
    secrets: dict[str, Any]


class WebOverrides(TypedDict, total=False):
    """The legacy web-config.json file next to config.py.

    Older dashboards saved their settings there. ``config_editor.
    load_web_overrides`` reads it (any JSON object) and ``migrate_web_config``,
    which ``runner.py`` calls when it loads config.py, moves these keys into
    config.py and retires the file. The miner no longer writes it. Each nested
    dict holds the ``values`` of the matching Config tab action. This is the
    shape the file is expected to have; the migration validates it.
    """

    streamers: list[dict[str, Any]]
    categories: list[str]
    category: dict[str, Any]
    sources: dict[str, bool]
    logging: dict[str, Any]
    updates: dict[str, Any]
    notifications: dict[str, WebOverrideNotification]
