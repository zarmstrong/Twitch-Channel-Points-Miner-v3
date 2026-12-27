# -*- coding: utf-8 -*-

"""Convert a conventional user-owned run.py into a declarative config.py."""

import ast
import builtins
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeGuard, cast

logger = logging.getLogger(__name__)
_LINE_PATTERN = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
# PEP 263: an encoding declaration is a comment on line 1, or on line 2 when
# line 1 is blank or a comment too.
_ENCODING_DECLARATION = re.compile(r"[ \t\f]*#.*?coding[:=][ \t]*[-\w.]+")
_BLANK_OR_COMMENT_LINE = re.compile(r"[ \t\f]*(?:#|$)")

CONFIG_VERSION = 19
# The dashboard's settings file from before they were saved in config.py.
WEB_CONFIG_FILENAME = "web-config.json"
STREAMER_SETTINGS_DEFAULTS = (
    ("make_predictions", "True"),
    ("follow_raid", "True"),
    ("claim_drops", "True"),
    ("claim_moments", "True"),
    ("watch_streak", "True"),
    ("streak_only", "False"),
    ("favorite", "False"),
    ("points_limit", "None"),
    ("community_goals", "False"),
    ("bet", "None"),
    ("chat", "None"),
    ("gift_sub_thanks", "False"),
    ("gift_sub_message", "None"),
)
# emoji is left out on purpose: its runtime default depends on the platform
# (off on Windows consoles), and an omitted argument keeps that default
# without the config needing any name that could be shadowed.
LOGGER_SETTINGS_DEFAULTS = (
    ("save", "True"),
    ("less", "False"),
    ("console_format", '"text"'),
    ("console_level", "logging.INFO"),
    ("console_username", "False"),
    ("time_zone", "None"),
    ("date_format", '"dd/mm/yy"'),
    ("file_format", '"text"'),
    ("file_level", "logging.DEBUG"),
    ("colored", "False"),
    ("color_palette", "ColorPalette()"),
    ("auto_clear", "True"),
    ("log_retention_days", "7"),
    ("daily_report", "False"),
    ("daily_report_time", '"00:00"'),
    ("username", "None"),
)
LOGGER_NOTIFICATION_SETTINGS = (
    "telegram",
    "discord",
    "webhook",
    "matrix",
    "pushover",
    "gotify",
    "email",
    "ntfy",
    "apprise",
)
LOGGER_NOTIFICATION_TEMPLATES = {
    "telegram": 'Telegram(chat_id=123456789, token="TOKEN", events=[])',
    "discord": 'Discord(webhook_api="https://discord.com/api/webhooks/...", events=[])',
    "webhook": 'Webhook(endpoint="https://example.com/webhook", method="POST", events=[])',
    "matrix": 'Matrix(username="USER", password="PASSWORD", homeserver="matrix.org", room_id="ROOM", events=[])',
    "pushover": 'Pushover(userkey="USER_KEY", token="TOKEN", priority=0, sound="pushover", events=[])',
    "gotify": 'Gotify(endpoint="https://example.com/message?token=TOKEN", priority=0, events=[])',
    "email": 'Email(host="smtp.example.com", port=587, sender="miner@example.com", recipients=["you@example.com"], events=[])',
    "ntfy": 'Ntfy(topic="YOUR_NTFY_TOPIC", events=[])',
    "apprise": 'Apprise(urls=["discord://WEBHOOK_ID/WEBHOOK_TOKEN"], events=[])',
}
BET_SETTINGS_DEFAULTS = (
    ("strategy", "None"),
    ("percentage", "None"),
    ("percentage_gap", "None"),
    ("max_points", "None"),
    ("minimum_points", "None"),
    ("stealth_mode", "None"),
    ("filter_condition", "None"),
    ("delay", "None"),
    ("delay_mode", "None"),
)
CONFIG_PRIORITY_ADDITIONS = ("Priority.FAVORITE",)
CONFIG_STREAMER_SOURCE_ADDITIONS = (
    "StreamerSource.STREAMERS",
    "StreamerSource.FOLLOWERS",
    "StreamerSource.CATEGORIES",
    "StreamerSource.BADGES",
    "StreamerSource.WILDCARD_CATEGORIES",
)
MINER_CONFIG_DEFAULTS = (
    ("claim_drops_startup", "False"),
    ("enable_analytics", "False"),
    ("disable_ssl_cert_verification", "False"),
    ("disable_at_in_nickname", "False"),
    ("update_check", "True"),
    ("update_check_interval_hours", "24"),
    ("streams_watched", "2"),
    ("android_login", "False"),
)
# followers_watch_streak's value depends on streamer_source_priority; see
# _followers_watch_streak_default.
FOLLOWERS_WATCH_STREAK_KEY = "followers_watch_streak"
MINE_CONFIG_DEFAULTS = (
    ("streamers_enabled", "True"),
    ("blacklist", "[]"),
    ("followers", "False"),
    ("followers_order", '"ASC"'),
    (FOLLOWERS_WATCH_STREAK_KEY, "True"),
    ("categories_enabled", "True"),
    ("categories", "[]"),
    ("category_drops_enabled", "True"),
    ("category_limit", "30"),
    ("category_sort", '"VIEWERS_DESC"'),
    ("category_campaign_order", '"ORDER"'),
    ("category_chat", "None"),
    ("category_log_level", "logging.INFO"),
    ("drop_item_art", "False"),
    ("print_open_drop_campaigns_on_load", "False"),
    ("scrape_drop_progress_on_load", "False"),
    ("log_drop_checks", "False"),
    ("track_category_streamer_points", "False"),
    ("category_refresh_interval_hours", "6"),
    ("drop_progress_stall_minutes", "10"),
    ("drop_pick_stickiness_minutes", "15"),
    ("watch_status_interval_minutes", "15"),
    ("watch_streak_max_minutes", "20"),
    ("category_drops_override_streamers", "False"),
    ("drop_badge_catalog", "True"),
    ("drop_badge_refresh_interval_hours", "1"),
    ("auto_mine_badge_drops", "False"),
    ("badge_drop_streamer_limit", "1"),
    ("wildcard_categories", "False"),
    ("wildcard_category_limit", "10"),
    ("wildcard_category_streamer_limit", "1"),
    ("wildcard_category_pin_active", "True"),
    ("wildcard_quests", "False"),
    ("watch_event_transport", '"gql"'),
    ("watch_pause_schedule", "None"),
    ("push_transport", '"pubsub"'),
    ("watch_streak_retry_rounds", "1"),
)
ANALYTICS_CONFIG_DEFAULTS = (
    ("host", '"127.0.0.1"'),
    ("port", "5000"),
    ("refresh", "5"),
    ("days_ago", "7"),
    ("password", "None"),
    ("log_poll_interval", "5"),
    ("trust_proxy_auth", "False"),
    ("allowed_hosts", "None"),
    ("history_retention_days", "730"),
    ("history_import_analytics", "True"),
)


class ConfigMigrationError(ValueError):
    pass


class ConfigDamagedError(ConfigMigrationError):
    """A failed in-place write left config.py partly written."""


class ConfigChangedError(ConfigMigrationError):
    """config.py changed on disk while it was being saved."""


class GeneratedConfigError(ConfigMigrationError):
    """The migration's own output doesn't compile; the input was valid."""


def _assignment_value(tree, name):
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else []
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == name for target in targets
        ):
            return node.value
    return None


def _config_dict(tree):
    value = _resolve_value(tree, _assignment_value(tree, "MINER_CONFIG"))
    return value if isinstance(value, ast.Dict) else None


def _dict_value(node, name):
    if not isinstance(node, ast.Dict):
        return None
    for key, value in zip(node.keys, node.values):
        if isinstance(key, ast.Constant) and key.value == name:
            return value
    return None


def _dict_names(node):
    return {
        key.value
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _dict_key_value(tree, key):
    resolved = _resolve_value(tree, key)
    if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
        return resolved.value
    return None


def _dict_has_literal_string_keys(node):
    return isinstance(node, ast.Dict) and all(
        isinstance(key, ast.Constant) and isinstance(key.value, str)
        for key in node.keys
    )


def _call_keyword(node, name):
    if not isinstance(node, ast.Call):
        return None
    for keyword in node.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _resolve_value(tree, node):
    seen = set()
    while isinstance(node, ast.Name) and node.id not in seen:
        seen.add(node.id)
        resolved = _assignment_value(tree, node.id)
        if resolved is None:
            break
        node = resolved
    return node


# Calls that can set a module-level name from a string.
NAMESPACE_CALLS = {"exec", "eval", "globals", "locals", "vars", "setattr"}


def bound_names(node):
    """The names a statement or expression node binds without an ast.Name."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.alias) and node.name != "*":
        return [node.asname or node.name.split(".")[0]]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return [node.name] if node.name else []
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    return []


def name_may_change(tree, name, reads=0):
    """Whether config.py may change or replace what a top-level name holds
    after its assignment.

    Only the file's literal value is read, but the miner gets the value as
    the whole file leaves it: a later NAME["x"] = ..., NAME.update(...), an
    alias, an import or a function that changes or replaces it wins. Any
    mention or binding of the name besides the assignment and `reads` plain
    reads counts, as do a wildcard import after it and calls such as exec()
    or globals() that can set it from a string.
    """
    nodes = list(ast.walk(tree))
    dynamic = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in NAMESPACE_CALLS
        for node in nodes
    ) or any(
        isinstance(node, ast.Attribute) and node.attr == "__dict__" for node in nodes
    )
    assigned = next(
        (
            node
            for node in tree.body
            if any(
                isinstance(target, ast.Name) and target.id == name
                for target in (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target] if isinstance(node, ast.AnnAssign) else []
                )
            )
        ),
        None,
    )
    mentions = sum(isinstance(node, ast.Name) and node.id == name for node in nodes)
    mentions += sum(bound_names(node).count(name) for node in nodes)
    # A = NAME = {...} binds A to the same value.
    aliased = isinstance(assigned, ast.Assign) and len(assigned.targets) > 1
    wildcard = assigned is not None and any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "*" for alias in node.names)
        and node.lineno > assigned.lineno
        for node in nodes
    )
    return mentions > 1 + reads or aliased or wildcard or dynamic


def _value_may_change(tree, name, reads=0):
    """name_may_change for name and each name its value is read from."""
    seen = set()
    while name not in seen:
        seen.add(name)
        if name_may_change(tree, name, reads):
            return True
        value = _assignment_value(tree, name)
        if not isinstance(value, ast.Name):
            return False
        # MINER_CONFIG = BASE reads BASE once.
        name, reads = value.id, 1
    return True


def _followers_watch_streak_default(tree, config, mine_config=None):
    """The followers_watch_streak value that keeps followed channels' streaks.

    Before the setting, a non-empty streamer_source_priority that left
    StreamerSource.FOLLOWERS out turned off watch streaks for followed
    channels not in STREAMERS. Returns "False" for such a list while
    Followers is on, "True" for an empty list or one that names
    StreamerSource.FOLLOWERS, and None otherwise: the setting is then left
    out (and the list kept as it is, see _followers_watch_streak_set), so
    the miner still reads the list.

    That includes such a list while Followers is off (or can't be read),
    where neither value keeps what the list did. Turning Followers on by
    hand in config.py kept the streaks off, which "True" would undo; turning
    it on in the dashboard added it to the list, which brought them back,
    which "False" would undo (that save writes "True" only while the setting
    is unset, see config_editor._update_sources). Left out, both still
    happen.
    """
    streaks = _followers_listed_streaks(tree, config)
    if streaks != "False":
        return streaks
    return "False" if read_followers_flag(tree, mine_config) is True else None


def read_followers_flag(tree, mine_config=None):
    """Whether MINE_CONFIG["followers"] is True as the miner gets it, or None
    when that can't be read from the file. mine_config is MINE_CONFIG's
    resolved value, read from tree when not given."""
    if mine_config is None:
        mine_config = _resolve_value(tree, _assignment_value(tree, "MINE_CONFIG"))
    if not _dict_has_literal_string_keys(mine_config) or _value_may_change(
        tree, "MINE_CONFIG"
    ):
        return None
    entries = [
        value
        for key, value in zip(mine_config.keys, mine_config.values)
        if key.value == "followers"
    ]
    if not entries:
        # The miner's default.
        return False
    if isinstance(entries[-1], ast.Name) and _value_may_change(
        tree, entries[-1].id, reads=1
    ):
        return None
    value = _resolve_value(tree, entries[-1])
    if not isinstance(value, ast.Constant):
        return None
    # The miner mines followed channels only when it is True itself.
    return value.value is True


def _followers_listed_streaks(tree, config):
    """followers_watch_streak as the list alone gives it (see
    _followers_watch_streak_default)."""
    if not _dict_has_literal_string_keys(config):
        return None
    # A later MINER_CONFIG["streamer_source_priority"] = ... (or an update(),
    # alias...) would give the miner another list than the literal one.
    if _value_may_change(tree, "MINER_CONFIG"):
        return None
    entries = [
        value
        for key, value in zip(config.keys, config.values)
        if key.value == "streamer_source_priority"
    ]
    if not entries:
        return "True"
    # Python keeps the last of repeated keys. A list held in a name can be
    # changed through it (PRIORITY.append(...)).
    if isinstance(entries[-1], ast.Name) and _value_may_change(
        tree, entries[-1].id, reads=1
    ):
        return None
    priority = _resolve_value(tree, entries[-1])
    if isinstance(priority, ast.Constant) and priority.value is None:
        return "True"
    if not isinstance(priority, (ast.List, ast.Tuple)):
        return None
    # Only <name>.<member>, with the name bound by an import of
    # StreamerSource and nothing else, is known to be a member: another
    # attribute (sources.preferred) or a StreamerSource the file binds itself
    # could be anything.
    enum_names = _streamer_source_names(tree)
    if any(
        _source_member(item, enum_names) and item.attr == "FOLLOWERS"
        for item in priority.elts
    ):
        return "True"
    if not _source_members_only(tree, priority):
        # A name, call or other attribute could hold StreamerSource.FOLLOWERS.
        return None
    # An empty list is the default order, which includes Followers.
    return "False" if priority.elts else "True"


def _source_member(item, enum_names) -> TypeGuard[ast.Attribute]:
    """Whether item is <name>.<member> with name in enum_names."""
    return (
        isinstance(item, ast.Attribute)
        and isinstance(item.value, ast.Name)
        and item.value.id in enum_names
    )


def _source_members_only(tree, node):
    """Whether a literal priority list holds only StreamerSource members (see
    _streamer_source_names) and constants, which the miner skips."""
    enum_names = _streamer_source_names(tree)
    return all(
        _source_member(item, enum_names) or isinstance(item, ast.Constant)
        for item in node.elts
    )


def _streamer_source_names(tree):
    """The names that only a top-level import binds to StreamerSource
    (`from TwitchChannelPointsMiner.classes.Settings import StreamerSource`,
    also `as SS`), and StreamerSource itself unless the file binds it some
    other way: a file that uses it without the import gets the import added
    (see the runner's late-import repair)."""
    names = set() if "StreamerSource" in rebound_names(tree) else {"StreamerSource"}
    expected = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            binding = import_binding(node, alias)
            if binding[:3] == (
                0,
                "TwitchChannelPointsMiner.classes.Settings",
                "StreamerSource",
            ):
                expected[binding[3]] = binding
    return names | (set(expected) - rebound_names(tree, expected=expected))


def _followers_watch_streak_set(tree, mine_config, default):
    """Whether MINE_CONFIG holds a Boolean followers_watch_streak once the
    migration has run: one already there, or default (see
    _followers_watch_streak_default) added to it.

    Without one, the miner decides followed channels' streaks from whether
    streamer_source_priority names StreamerSource.FOLLOWERS, so the list
    must stay as it is.
    """
    # A ** unpacking could replace the value.
    if not _dict_has_literal_string_keys(mine_config):
        return False
    # A later MINE_CONFIG = ..., MINE_CONFIG.update(...), alias... can drop
    # or replace the setting in the literal dict, so the miner might not see
    # it.
    if _value_may_change(tree, "MINE_CONFIG"):
        return False
    entries = [
        value
        for key, value in zip(mine_config.keys, mine_config.values)
        if key.value == FOLLOWERS_WATCH_STREAK_KEY
    ]
    if not entries:
        return default is not None
    # Python keeps the last of repeated keys. A name read here can be bound
    # again after the assignment _resolve_value reads (STREAK = False, then
    # STREAK = None), so its value may not be that one.
    if isinstance(entries[-1], ast.Name) and _value_may_change(
        tree, entries[-1].id, reads=1
    ):
        return False
    value = _resolve_value(tree, entries[-1])
    return isinstance(value, ast.Constant) and isinstance(value.value, bool)


def _missing_call_defaults(call, call_name, defaults):
    if (
        not isinstance(call, ast.Call)
        or _call_name(call.func) != call_name
        or any(keyword.arg is None for keyword in call.keywords)
        # Positional arguments set settings this keyword check can't see, and
        # adding the same setting as a keyword makes the call raise TypeError.
        # Leave such calls alone: unset settings already use their defaults.
        or call.args
    ):
        return []
    existing = {keyword.arg for keyword in call.keywords}
    return [f"{name}={value}" for name, value in defaults if name not in existing]


def _commented_call_defaults(source, line_offsets, call, names):
    if not isinstance(call, ast.Call) or any(
        keyword.arg is None for keyword in call.keywords
    ):
        return []
    existing = {keyword.arg for keyword in call.keywords}
    missing = [name for name in names if name not in existing]
    if not missing:
        return []

    # A parsed node always has its end position.
    end_lineno = cast(int, call.end_lineno)
    end_col_offset = cast(int, call.end_col_offset)
    closing_offset = _source_offset(line_offsets, end_lineno, end_col_offset - 1)
    closing_line_start = line_offsets[end_lineno - 1]
    closing_prefix = source[closing_line_start:closing_offset]
    if closing_prefix.strip():
        # Keep compact calls compact. Adding line comments before their closing
        # delimiter can comment out surrounding syntax, especially when the
        # call is nested in a single-line dictionary.
        return []

    candidates: list[ast.expr | ast.keyword] = [*call.args, *call.keywords]
    if candidates:
        first = candidates[0]
        indent = source[
            line_offsets[first.lineno - 1] : _source_offset(
                line_offsets, first.lineno, first.col_offset
            )
        ]
    else:
        call_line_start = line_offsets[call.lineno - 1]
        indent = (
            source[
                call_line_start : _source_offset(
                    line_offsets, call.lineno, call.col_offset
                )
            ]
            + "    "
        )
    return [
        (
            closing_line_start,
            "".join(
                f"{indent}# {name}={LOGGER_NOTIFICATION_TEMPLATES[name]},\n"
                for name in missing
            ),
        )
    ]


def _name_is_imported(statements, name):
    """Whether a top-level import among statements binds name."""
    for node in statements:
        if isinstance(node, ast.Import):
            if any(
                (alias.asname or alias.name.split(".")[0]) == name
                for alias in node.names
            ):
                return True
        elif isinstance(node, ast.ImportFrom):
            if any((alias.asname or alias.name) == name for alias in node.names):
                return True
    return False


def module_header_end(source, tree):
    """Where a statement inserted at the top of a module can go.

    Returns (0-based line, UTF-8 byte column). A shebang only works on line 1,
    an encoding declaration only on line 1 or 2, the docstring only as the
    first statement, and `from __future__` imports must come before every
    other statement, so all of them stay above. The column is not 0 only when
    the first other statement shares the header's last logical line (after a
    `;`, possibly past a backslash continuation).
    """
    lines = [line.rstrip("\r\n") for line in _LINE_PATTERN.findall(source)[:2]]
    header = 0
    if lines and (lines[0].startswith("#!") or _ENCODING_DECLARATION.match(lines[0])):
        header = 1
    if (
        len(lines) > 1
        and _BLANK_OR_COMMENT_LINE.match(lines[0])
        and _ENCODING_DECLARATION.match(lines[1])
    ):
        header = 2
    body = tree.body
    index = 0
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        index = 1
    while (
        index < len(body)
        and isinstance(body[index], ast.ImportFrom)
        and body[index].module == "__future__"
    ):
        index += 1
    if index:
        last = body[index - 1]
        if index < len(body) and _same_logical_line(source, last, body[index]):
            following = body[index]
            return following.lineno - 1, following.col_offset
        line_offsets = _line_start_offsets(source)
        extra = _continued_lines(source, line_offsets, last)
        header = max(header, last.end_lineno + extra)
    return header, 0


def _continued_lines(source, line_offsets, node):
    """How many physical lines a trailing backslash joins to node's last
    line (a docstring followed by a backslash, then a blank or comment line).
    Inserting on one of them would land inside node's logical line."""
    lines = line_offsets.lines
    index = node.end_lineno - 1
    rest = source[
        _source_offset(line_offsets, node.end_lineno, node.end_col_offset) : (
            line_offsets[index] + len(lines[index]) if index < len(lines) else None
        )
    ]
    extra = 0
    while _code_only(rest.rstrip("\r\n")).rstrip(" \t\f").endswith("\\"):
        index += 1
        if index >= len(lines):
            break
        extra += 1
        rest = lines[index]
    return extra


def _line_after(line_offsets, node, extra):
    """Offset of the line after node's last line and the extra lines joined
    to it, or the end of the source."""
    index = node.end_lineno + extra
    if index < len(line_offsets):
        return line_offsets[index]
    lines = line_offsets.lines
    return line_offsets[len(lines) - 1] + len(lines[-1]) if lines else 0


def _same_logical_line(source, first, second):
    """Whether second starts on first's logical line: after a `;`, on the
    same physical line or past a backslash continuation. Inserted statements
    then go right before second, so they end that logical line."""
    if second.lineno == first.end_lineno:
        return True
    line_offsets = _line_start_offsets(source)
    between = _code_only(
        source[
            _source_offset(line_offsets, first.end_lineno, first.end_col_offset) : (
                _source_offset(line_offsets, second.lineno, second.col_offset)
            )
        ]
    )
    joined = re.sub(r"\\(?:\r\n|\r|\n)", "", between)
    return "\n" not in joined and "\r" not in joined


def _header_offset(source, line_offsets, tree):
    line, col_offset = module_header_end(source, tree)
    return _source_offset(line_offsets, line + 1, col_offset)


def _first_statement_edited(line_offsets, tree, edits):
    """Index of the first top-level statement any of edits changes."""
    offsets = [edit[0] for edit in edits]
    for index, node in enumerate(tree.body):
        # A decorated def or class starts at its first decorator.
        first = (getattr(node, "decorator_list", None) or [node])[0]
        start = _source_offset(line_offsets, first.lineno, first.col_offset)
        end = _source_offset(line_offsets, node.end_lineno, node.end_col_offset)
        if any(start <= offset <= end for offset in offsets):
            return index
    return len(tree.body)


def _import_offset(source, line_offsets, tree, first_use):
    """Where missing imports go: below the last top-level import, or else
    below CONFIG_VERSION, that comes before tree.body[first_use], the first
    statement that will use them. Failing both, below the module header."""
    above_first_use = tree.body[:first_use]
    imports = [
        node
        for node in above_first_use
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    if imports:
        node = imports[-1]
        following = _statement_on_same_line(source, line_offsets, tree, node)
        if following is not None:
            return following
        extra = _continued_lines(source, line_offsets, node)
        if extra:
            return _line_after(line_offsets, node, extra)
        end = _source_offset(line_offsets, node.end_lineno, node.end_col_offset)
        # Keep a trailing `;` (`import os;`) with its statement.
        semicolon = re.match(r"[ \t]*;", source[end:])
        if semicolon:
            end += semicolon.end()
        # And a trailing comment with its line: insert below that line.
        comment = re.match(r"[ \t]*#[^\r\n]*(?:\r\n|\r|\n)?", source[end:])
        return end + comment.end() if comment else end
    for node in above_first_use:
        # _assignment_value reads only body; type_ignores=[] is the default
        # from Python 3.13.
        module = ast.Module(body=[node], type_ignores=[])
        if _assignment_value(module, "CONFIG_VERSION") is not None:
            following = _statement_on_same_line(source, line_offsets, tree, node)
            if following is not None:
                return following
            return _line_after(
                line_offsets, node, _continued_lines(source, line_offsets, node)
            )
    return _header_offset(source, line_offsets, tree)


def _import_edit(source, line_offsets, tree, first_use, statements):
    """The edit adding statements above tree.body[first_use]."""
    import_offset = _import_offset(source, line_offsets, tree, first_use)
    # A line break is only missing after an import's last character; a header
    # offset is a line start or follows `; `.
    prefix = (
        "\n" if import_offset and source[import_offset - 1] not in "\r\n\t ;" else ""
    )
    return (import_offset, prefix + "\n".join(statements) + "\n")


def _statement_on_same_line(source, line_offsets, tree, node):
    """Offset of the statement after node when it follows a `;` on node's
    last logical line; inserting below node would put the insertion after it,
    or (past a backslash continuation) in the middle of that logical line."""
    index = tree.body.index(node) + 1
    if index < len(tree.body) and _same_logical_line(source, node, tree.body[index]):
        following = tree.body[index]
        return _source_offset(line_offsets, following.lineno, following.col_offset)
    return None


def _warn_omitted_defaults(source_name, call_name, names):
    logger.warning(
        f"{source_name} may bind a name these {call_name} defaults use (an "
        "assignment, another import, a parameter or a wildcard import), so the "
        "migration did not "
        f"add {', '.join(names)}. The built-in defaults apply; add them to "
        f"{call_name}(...) to change them.",
        extra={"emoji": ":warning:"},
    )


def _warn_omitted_additions(source_name, option, enum_name, additions):
    logger.warning(
        f"{source_name} may bind {enum_name} itself (an assignment, another "
        "import, a parameter or a wildcard import), so the migration did not add "
        f"{', '.join(additions)} to MINER_CONFIG[{option!r}]. Add them there "
        "to use them.",
        extra={"emoji": ":warning:"},
    )


def _enum_list_additions(
    source,
    tree,
    node,
    additions,
    enum_name,
    import_statement,
    required_imports,
    rebound,
    where: tuple[str, str],
):
    """The members of additions node lacks; where is (source_name, option)."""
    existing_members = {
        item.attr
        for item in node.elts
        if isinstance(item, ast.Attribute) and isinstance(item.attr, str)
    }
    prefix = next(
        (
            _source(source, item.value)
            for item in node.elts
            if isinstance(item, ast.Attribute)
        ),
        None,
    )
    if prefix is None:
        if enum_name in rebound:
            additions_left = [
                addition
                for addition in additions
                if addition.rsplit(".", 1)[-1] not in existing_members
            ]
            if additions_left:
                _warn_omitted_additions(*where, enum_name, additions_left)
            return []
        prefix = enum_name
        if import_statement not in required_imports:
            required_imports.append(import_statement)
    return [
        f"{prefix}.{addition.rsplit('.', 1)[-1]}"
        for addition in additions
        if addition.rsplit(".", 1)[-1] not in existing_members
    ]


class _LineOffsets(list):
    """Character start offsets per line, plus the text of each line.

    Lines end only at the tokenizer's line breaks (CRLF, CR, LF), not at every
    character that str.splitlines() treats as a break.
    """

    __slots__ = ("lines",)
    lines: list[str]


def _line_start_offsets(source):
    lines = _LINE_PATTERN.findall(source)
    offsets = _LineOffsets()
    offset = 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)
    if not offsets or offset == len(source):
        offsets.append(offset)
    offsets.lines = lines
    return offsets


def _source_offset(line_offsets, lineno, col_offset):
    """Convert an ast (UTF-8 byte) column on a line to a character index."""
    start = line_offsets[lineno - 1]
    lines = line_offsets.lines
    line = lines[lineno - 1] if lineno - 1 < len(lines) else ""
    if line.isascii():
        return start + col_offset
    chars = len(line.encode("utf-8")[:col_offset].decode("utf-8", errors="ignore"))
    return start + chars


def _code_only(text):
    """text with its comments blanked out. Only for gaps between a dict's
    keys and values, which hold no strings, so every `#` starts a comment."""
    return re.sub(r"#[^\r\n]*", lambda match: " " * len(match.group()), text)


def _entry_start(source, line_offsets, node, index):
    """Where dict entry index starts, including parentheses around its key
    (or the `**` of an unpacked mapping)."""
    key = node.keys[index]
    value = node.values[index]
    first = key if key is not None else value
    start = _source_offset(line_offsets, first.lineno, first.col_offset)
    if index:
        previous = node.values[index - 1]
        gap_start = _source_offset(
            line_offsets, previous.end_lineno, previous.end_col_offset
        )
    else:
        # Just after the opening brace.
        gap_start = _source_offset(line_offsets, node.lineno, node.col_offset) + 1
    gap = _code_only(source[gap_start:start])
    # The previous value's closing parentheses and the separating comma come
    # first; anything opened after them wraps this entry.
    tail = gap.rsplit(",", 1)[-1] if index else gap
    tail_start = start - len(tail)
    marker = "**" if key is None else "("
    position = tail.find(marker)
    return tail_start + position if position >= 0 else start


# Whitespace, line continuations and comments, then a `)`. A comment runs to
# its line break, so each input has one way to match (no backtracking blowup
# on a run of `#`): the `)` closing a value always follows on a later line.
_CLOSING_PAREN = re.compile(r"(?:\s|\\|#[^\r\n]*[\r\n])*\)")


def _entry_value_end(source, line_offsets, key, value):
    """Where a dict entry's value ends, including parentheses around it."""
    value_start = _source_offset(line_offsets, value.lineno, value.col_offset)
    end = _source_offset(line_offsets, value.end_lineno, value.end_col_offset)
    if key is None:
        return end
    key_end = _source_offset(line_offsets, key.end_lineno, key.end_col_offset)
    between = _code_only(source[key_end:value_start])
    opened = between[between.index(":") + 1 :].count("(")
    while opened:
        closing = _CLOSING_PAREN.match(source, end)
        if closing is None:
            break
        end = closing.end()
        opened -= 1
    return end


def _dict_entry_removal(source, line_offsets, tree, node, name):
    """Return a source edit removing a statically resolvable dictionary entry.

    The edit spans the whole entry, including parentheses around its key or
    value (`"password": ("secret")`), so no stray `(` or `)` is left behind.
    """
    index = next(
        (
            index
            for index, key in enumerate(node.keys)
            if _dict_key_value(tree, key) == name
        ),
        None,
    )
    if index is None:
        return None

    key = node.keys[index]
    value = node.values[index]
    start = _entry_start(source, line_offsets, node, index)
    if index + 1 < len(node.keys):
        return start, _entry_start(source, line_offsets, node, index + 1), ""

    end = _entry_value_end(source, line_offsets, key, value)
    closing = _source_offset(line_offsets, node.end_lineno, node.end_col_offset - 1)
    trailing = _code_only(source[end:closing])
    comma = trailing.find(",")
    if comma >= 0:
        return start, end + comma + 1, ""
    if index:
        previous = node.values[index - 1]
        previous_end = _source_offset(
            line_offsets, previous.end_lineno, previous.end_col_offset
        )
        separator = _code_only(source[previous_end:start]).rfind(",")
        if separator >= 0:
            start = previous_end + separator
    return start, end, ""


def _apply_edits(source, edits):
    migrated = source
    normalized = [
        edit if len(edit) == 3 else (edit[0], edit[0], edit[1]) for edit in edits
    ]
    for start, end, replacement in sorted(normalized, reverse=True):
        migrated = migrated[:start] + replacement + migrated[end:]
    return migrated


def _redact_miner_password(source, source_name="config.py"):
    """Return source without any miner password entry: a dict can name a key
    more than once, and the last one is the value Python keeps."""
    # Keep "redact" in this name: CodeQL treats a call whose name says
    # "password" as sensitive data unless the name also says it's redacted,
    # and flags every backup write.
    tree = ast.parse(source, filename=source_name)
    while True:
        config = _config_dict(tree)
        edit = (
            None
            if config is None
            else _dict_entry_removal(
                source, _line_start_offsets(source), tree, config, "password"
            )
        )
        if not edit:
            return source
        # One entry at a time: removing the last entry also takes the comma
        # before it, which would overlap removing the entry before that.
        source = _apply_edits(source, [edit])
        try:
            tree = ast.parse(source, filename=source_name)
        except SyntaxError:
            # Left for the caller's own check of its output.
            return source


def _closing_line_insertion(source, line_offsets, node, lines):
    closing_offset = _source_offset(
        line_offsets, node.end_lineno, node.end_col_offset - 1
    )
    closing_line_start = line_offsets[node.end_lineno - 1]
    closing_prefix = source[closing_line_start:closing_offset]
    if isinstance(node, ast.Dict):
        # Callers pass only dicts whose keys are all string constants
        # (_dict_has_literal_string_keys), so no key is a ** unpacking's None.
        candidates = cast(list[ast.expr], node.keys)
        final_candidates = node.values
    else:
        candidates = [
            *getattr(node, "args", []),
            *getattr(node, "keywords", []),
            *getattr(node, "elts", []),
        ]
        final_candidates = candidates
    if closing_prefix.strip():
        trimmed = closing_prefix.rstrip()
        if candidates and trimmed.endswith(","):
            separator = "" if closing_prefix.endswith((" ", "\t")) else " "
        else:
            separator = ", " if candidates else ""
        return [(closing_offset, separator + ", ".join(lines))]

    indent = closing_prefix + "    "
    if candidates:
        first_indent = source[
            line_offsets[candidates[0].lineno - 1] : _source_offset(
                line_offsets, candidates[0].lineno, candidates[0].col_offset
            )
        ]
        # Unless the first element shares the opening line (`X = {"a": 1,`),
        # where the text before it isn't an indent.
        if not first_indent.strip():
            indent = first_indent
    insertions = [(closing_line_start, "".join(f"{indent}{line},\n" for line in lines))]
    if final_candidates:
        last = final_candidates[-1]
        last_end = _source_offset(line_offsets, last.end_lineno, last.end_col_offset)
        # Step past parentheses around the last element (`"x": ("v")`), so
        # the comma goes after them, not inside where it makes a tuple.
        while True:
            closing = _CLOSING_PAREN.match(source, last_end)
            if closing is None or closing.end() > closing_offset:
                break
            last_end = closing.end()
        if not source[last_end:closing_offset].lstrip().startswith(","):
            insertions.append((last_end, ","))
    return insertions


def _config_version(tree):
    value = _assignment_value(tree, "CONFIG_VERSION")
    if value is None:
        return 0
    if not isinstance(value, ast.Constant) or not isinstance(value.value, int):
        raise ConfigMigrationError("CONFIG_VERSION must be an integer")
    return value.value


def _checked_output(migrated, source_name):
    """Return the migrated source, or raise GeneratedConfigError if it's invalid."""
    try:
        # compile, not ast.parse: only the compiler rejects some errors, such
        # as a __future__ import that no longer comes first.
        compile(migrated, source_name, "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as error:
        raise GeneratedConfigError(
            f"Migration generated invalid {source_name}: {error}"
        ) from error
    return migrated


def migrate_config_source(source, source_name="config.py", legacy_sources=False):
    """Upgrade config.py's source to CONFIG_VERSION.

    legacy_sources: a web-config.json "sources" entry is still to be moved
    into config.py. That changes streamer_source_priority the old way, so the
    followers_watch_streak value read from the list now could be wrong; it is
    left out, and the dashboard's migration writes it from the list it leaves
    (see config_editor._migrate_legacy_sources).
    """
    try:
        tree = ast.parse(source, filename=source_name)
        # The compiler also rejects some files ast.parse accepts, such as a
        # __future__ import that isn't first, which older migrations could
        # write. Such a file is invalid input, so it can be recovered from a
        # backup; only invalid output counts as GeneratedConfigError.
        compile(tree, source_name, "exec", dont_inherit=True)
    except SyntaxError as error:
        raise ConfigMigrationError(f"Cannot parse {source_name}: {error}") from error

    version = _config_version(tree)
    if version > CONFIG_VERSION:
        raise ConfigMigrationError(
            f"{source_name} uses unsupported CONFIG_VERSION {version}; "
            f"this release supports up to {CONFIG_VERSION}"
        )
    config = _config_dict(tree)
    if config is None:
        raise ConfigMigrationError("MINER_CONFIG must be a dictionary")

    redacted = _redact_miner_password(source, source_name)
    if redacted != source:
        source = _checked_output(redacted, source_name)
        tree = ast.parse(source, filename=source_name)
        config = _config_dict(tree)

    line_offsets = _line_start_offsets(source)
    # (offset, insertion) or (start, end, replacement), see _apply_edits.
    edits: list[tuple[int, str] | tuple[int, int, str]] = []
    # Edits from here on may use the names in required_imports.
    first_default_edit = len(edits)
    if version == CONFIG_VERSION:
        migrated = _checked_output(_apply_edits(source, edits), source_name)
        return migrated, version, version
    config_names = _dict_names(config)
    safe_config = _dict_has_literal_string_keys(config)
    missing_miner_options = (
        [
            f"{name!r}: {value}"
            for name, value in MINER_CONFIG_DEFAULTS
            if name not in config_names
        ]
        if safe_config
        else []
    )
    required_imports = []
    rebound = rebound_names(tree)
    if safe_config and "priority" not in config_names and "Priority" in rebound:
        # The miner's built-in order applies instead, and it has no FAVORITE.
        logger.warning(
            f"{source_name} may bind Priority itself (an assignment, another "
            "import or a wildcard import), so the migration did not add "
            "MINER_CONFIG['priority']. The built-in order applies (STREAK, "
            "DROPS, ORDER, without FAVORITE); add 'priority' to MINER_CONFIG "
            "to change it.",
            extra={"emoji": ":warning:"},
        )
    if safe_config and "priority" not in config_names and "Priority" not in rebound:
        missing_miner_options.append(
            "'priority': [Priority.STREAK, Priority.DROPS, Priority.ORDER, "
            "Priority.FAVORITE]"
        )
        required_imports.append(
            "from TwitchChannelPointsMiner.classes.Settings import Priority"
        )
    if (
        safe_config
        and "streamer_source_priority" not in config_names
        and "StreamerSource" in rebound
    ):
        # The built-in order is the same list, so nothing changes.
        logger.warning(
            f"{source_name} may bind StreamerSource itself (an assignment, "
            "another import or a wildcard import), so the migration did not add "
            "MINER_CONFIG['streamer_source_priority']. The built-in order "
            "applies; add 'streamer_source_priority' to MINER_CONFIG to change it.",
            extra={"emoji": ":warning:"},
        )
    if (
        safe_config
        and "streamer_source_priority" not in config_names
        and "StreamerSource" not in rebound
    ):
        missing_miner_options.append(
            "'streamer_source_priority': [StreamerSource.STREAMERS, "
            "StreamerSource.FOLLOWERS, StreamerSource.CATEGORIES, "
            "StreamerSource.BADGES, StreamerSource.WILDCARD_CATEGORIES]"
        )
        required_imports.append(
            "from TwitchChannelPointsMiner.classes.Settings import StreamerSource"
        )
    if missing_miner_options:
        edits.extend(
            _closing_line_insertion(source, line_offsets, config, missing_miner_options)
        )
    streamer_settings = _resolve_value(tree, _dict_value(config, "streamer_settings"))
    missing = _missing_call_defaults(
        streamer_settings, "StreamerSettings", STREAMER_SETTINGS_DEFAULTS
    )
    if missing:
        edits.extend(
            _closing_line_insertion(source, line_offsets, streamer_settings, missing)
        )

    bet_settings = _resolve_value(tree, _call_keyword(streamer_settings, "bet"))
    if bet_settings is not None:
        missing = _missing_call_defaults(
            bet_settings, "BetSettings", BET_SETTINGS_DEFAULTS
        )
        if missing:
            edits.extend(
                _closing_line_insertion(source, line_offsets, bet_settings, missing)
            )

    for logger_settings in _find_calls(tree, "LoggerSettings"):
        logger_names = {
            keyword.arg
            for keyword in logger_settings.keywords
            if keyword.arg is not None
        }
        email_import = "from TwitchChannelPointsMiner.classes.Email import Email"
        if "email" not in logger_names and email_import not in required_imports:
            required_imports.append(email_import)
        missing = []
        omitted = []
        for default in _missing_call_defaults(
            logger_settings, "LoggerSettings", LOGGER_SETTINGS_DEFAULTS
        ):
            if _uses_any(default.split("=", 1)[1], rebound):
                omitted.append(default.split("=", 1)[0])
            else:
                missing.append(default)
        if omitted:
            # The class defaults are the same values, so nothing changes, but
            # the options don't appear in config.py.
            _warn_omitted_defaults(source_name, "LoggerSettings", omitted)
        if missing:
            values = [default.split("=", 1)[1] for default in missing]
            if _uses_any_of(values, {"logging"}) and (
                "import logging" not in required_imports
            ):
                required_imports.append("import logging")
            color_palette_import = (
                "from TwitchChannelPointsMiner.logger import ColorPalette"
            )
            if _uses_any_of(values, {"ColorPalette"}) and (
                color_palette_import not in required_imports
            ):
                required_imports.append(color_palette_import)
            edits.extend(
                _closing_line_insertion(source, line_offsets, logger_settings, missing)
            )
        edits.extend(
            _commented_call_defaults(
                source,
                line_offsets,
                logger_settings,
                LOGGER_NOTIFICATION_SETTINGS,
            )
        )

    priority = _resolve_value(tree, _dict_value(config, "priority"))
    if isinstance(priority, (ast.List, ast.Tuple)):
        missing = _enum_list_additions(
            source,
            tree,
            priority,
            CONFIG_PRIORITY_ADDITIONS,
            "Priority",
            "from TwitchChannelPointsMiner.classes.Settings import Priority",
            required_imports,
            rebound,
            (source_name, "priority"),
        )
        if missing:
            edits.extend(
                _closing_line_insertion(source, line_offsets, priority, missing)
            )

    # Read before the additions below name every source in the list.
    mine_config = _resolve_value(tree, _assignment_value(tree, "MINE_CONFIG"))
    followers_watch_streak = (
        None
        if legacy_sources
        else _followers_watch_streak_default(tree, config, mine_config)
    )
    source_priority = _resolve_value(
        tree, _dict_value(config, "streamer_source_priority")
    )
    # An empty list is the default order and stays []. Without a Boolean
    # followers_watch_streak the list still decides followed channels'
    # streaks, and adding StreamerSource.FOLLOWERS would turn them on.
    if (
        isinstance(source_priority, (ast.List, ast.Tuple))
        and source_priority.elts
        # The members added are written with the prefix of the list's
        # entries, which must be StreamerSource's (not sources.preferred).
        and _source_members_only(tree, source_priority)
        and _followers_watch_streak_set(tree, mine_config, followers_watch_streak)
    ):
        missing = _enum_list_additions(
            source,
            tree,
            source_priority,
            CONFIG_STREAMER_SOURCE_ADDITIONS,
            "StreamerSource",
            "from TwitchChannelPointsMiner.classes.Settings import StreamerSource",
            required_imports,
            rebound,
            (source_name, "streamer_source_priority"),
        )
        if missing:
            edits.extend(
                _closing_line_insertion(source, line_offsets, source_priority, missing)
            )

    if isinstance(mine_config, ast.Dict):
        mine_names = _dict_names(mine_config)
        mine_defaults = [
            (
                name,
                followers_watch_streak if name == FOLLOWERS_WATCH_STREAK_KEY else value,
            )
            for name, value in MINE_CONFIG_DEFAULTS
        ]
        missing_mine_options = (
            [
                f"{name!r}: {value}"
                for name, value in mine_defaults
                if value is not None
                and name not in mine_names
                and not _uses_any(value, rebound)
            ]
            if _dict_has_literal_string_keys(mine_config)
            else []
        )
        if missing_mine_options:
            if (
                "category_log_level" not in mine_names
                and "logging" not in rebound
                and "import logging" not in required_imports
            ):
                required_imports.append("import logging")
            edits.extend(
                _closing_line_insertion(
                    source, line_offsets, mine_config, missing_mine_options
                )
            )

    analytics_config = _resolve_value(tree, _assignment_value(tree, "ANALYTICS_CONFIG"))
    if _dict_has_literal_string_keys(analytics_config):
        missing_analytics_options = [
            f"{name!r}: {value}"
            for name, value in ANALYTICS_CONFIG_DEFAULTS
            if name not in _dict_names(analytics_config)
        ]
        if missing_analytics_options:
            edits.extend(
                _closing_line_insertion(
                    source,
                    line_offsets,
                    analytics_config,
                    missing_analytics_options,
                )
            )

    first_use = _first_statement_edited(line_offsets, tree, edits[first_default_edit:])
    # The missing imports go above the first statement that uses them, so an
    # import of the same name counts only when it is already above it (one
    # below would bind the name too late and the config would raise NameError).
    # A name the config binds some other way is never imported over it.
    required_imports = [
        statement
        for statement in required_imports
        if statement.split()[-1] not in rebound
        and not _name_is_imported(tree.body[:first_use], statement.split()[-1])
    ]
    if required_imports:
        edits.append(
            _import_edit(source, line_offsets, tree, first_use, required_imports)
        )

    version_node = _assignment_value(tree, "CONFIG_VERSION")
    if version_node is None:
        version_offset = _header_offset(source, line_offsets, tree)
        edits.append(
            (version_offset, version_offset, f"CONFIG_VERSION = {CONFIG_VERSION}\n")
        )
    else:
        start = _source_offset(
            line_offsets, version_node.lineno, version_node.col_offset
        )
        end = _source_offset(
            line_offsets, version_node.end_lineno, version_node.end_col_offset
        )
        edits.append((start, end, str(CONFIG_VERSION)))

    migrated = _checked_output(_apply_edits(source, edits), source_name)
    return migrated, version, CONFIG_VERSION


def _backup_version(backup, config_name):
    # Sort config.py.v9.bak before config.py.v11.bak (not lexicographically).
    version = backup.name[len(config_name) + 2 : -len(".bak")]
    return (0, int(version)) if version.isdigit() else (-1, 0)


def _legacy_sources_pending(path):
    """Whether web-config.json next to config.py still has a "sources" entry
    for the dashboard's migration to move into config.py."""
    web_config = path.with_name(WEB_CONFIG_FILENAME)
    if not web_config.is_file():
        return False
    try:
        data = json.loads(web_config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # The dashboard's migration refuses it too, so it may still be fixed
        # and moved: decide nothing from the list until then.
        return True
    return not isinstance(data, dict) or "sources" in data


def migrate_config(config_path):
    path = Path(config_path)
    if path.is_symlink():
        raise ConfigMigrationError(
            f"Refusing to migrate symlinked configuration {path}"
        )
    current_source = path.read_text(encoding="utf-8")
    # Windows editors can save "UTF-8 with BOM"; ast.parse() and compile()
    # reject the U+FEFF, so drop it and write the file back without it.
    had_bom = current_source.startswith("\ufeff")
    current_source = current_source.removeprefix("\ufeff")
    source = current_source
    recovery_backup = None
    legacy_sources = _legacy_sources_pending(path)
    try:
        migrated, old_version, new_version = migrate_config_source(
            source, path.name, legacy_sources
        )
    except ConfigMigrationError as error:
        # Recover from a backup only when config.py itself doesn't parse. A
        # valid file the migration can't handle must stay as it is: recovering
        # would overwrite it with an older backup's settings.
        if isinstance(error, GeneratedConfigError) or not isinstance(
            error.__cause__, SyntaxError
        ):
            raise
        backups = [
            backup
            for backup in sorted(
                path.parent.glob(f"{path.name}.v*.bak"),
                key=lambda candidate: _backup_version(candidate, path.name),
            )
            if not backup.is_symlink() and backup.is_file()
        ]
        if not backups:
            raise
        recovery_backup = backups[-1]
        source = recovery_backup.read_text(encoding="utf-8").removeprefix("\ufeff")
        migrated, old_version, new_version = migrate_config_source(
            source, path.name, legacy_sources
        )
    if migrated == current_source and not had_bom:
        return False
    # Dropping the BOM is a re-save, not a migration: the version is unchanged,
    # so neither create a backup nor check an existing one from an earlier run.
    bom_only = recovery_backup is None and migrated == current_source

    backup = (
        None
        if recovery_backup is not None or bom_only
        else path.with_name(f"{path.name}.v{old_version}.bak")
    )
    write_config(
        path,
        current_source,
        migrated,
        backup,
        replaceable=_late_imports_backup_text(path) if backup else None,
    )
    return True


def late_imports_backup(path):
    """Where the runner's late-import repair keeps the text it replaced."""
    path = Path(path)
    return path.with_name(f"{path.name}.late-imports.bak")


def _late_imports_backup_text(path):
    backup = late_imports_backup(path)
    try:
        # Not a FIFO or device either: opening one can block.
        if backup.is_symlink() or not backup.is_file():
            return None
        return backup.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _kept_as(text, replaceable):
    """Whether text, a backup's, is kept as replaceable: the same, or the same
    once every miner password is removed from both. Earlier releases took out
    one entry per removal, so for a config that named it more than once, a
    backup they wrote can hold more of them than the text it was made from."""
    if replaceable is None:
        return False
    if text == replaceable:
        return True
    try:
        return _redact_miner_password(text) == _redact_miner_password(replaceable)
    except (SyntaxError, ValueError):
        return False


def reads_text(path, text):
    """Whether the file at path holds exactly text. False when it can't be
    read, for example because it's gone."""
    try:
        return path.read_text(encoding="utf-8") == text
    except (OSError, UnicodeDecodeError):
        return False


def update_current_version_backup(path, old_text, new_text):
    """Replace the text of config.py.v<CONFIG_VERSION>.bak with new_text (the
    miner password removed) when it holds exactly old_text.

    Removing the miner password from a config already at CONFIG_VERSION keeps
    the result under that name. Once config.py changes from that text to
    new_text some other way, the next schema upgrade, which keeps config.py
    under the same name, would refuse a backup that differs. Bringing it up to
    date keeps it for recovering a config.py that no longer parses. When that
    fails, the backup is left as it is: it still parses, so recovery can use
    it, and migrate_config replaces it at the next schema upgrade as long as
    config.py.late-imports.bak holds the same text. Call this only when
    old_text is kept there. Returns the backup's path when it still holds
    old_text, otherwise None.
    """
    backup = path.with_name(f"{path.name}.v{CONFIG_VERSION}.bak")
    try:
        # Not a FIFO or device either: opening one can block. Both checks
        # raise on Python 3.11-3.13 when the folder can't be searched.
        if backup.is_symlink() or not backup.is_file():
            return None
    except OSError:
        return None
    if not reads_text(backup, old_text):
        return None
    try:
        _replace_text(
            backup, _redact_miner_password(new_text, path.name), expected=old_text
        )
    except ConfigChangedError:
        return None
    except OSError:
        return backup
    return None


def _replace_text(path, text, expected):
    """Replace the file at path, which holds expected, with text, written as
    a text-mode file would be, keeping its mode. Either it holds text
    afterwards, or, when this raises, it's left as it was: ConfigChangedError
    when it no longer held expected right before the replacement."""
    temporary = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".updating", dir=path.parent
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.replace("\n", os.linesep).encode("utf-8"))
        shutil.copystat(path, temporary)
        if not reads_text(path, expected):
            raise ConfigChangedError(f"{path} changed while it was being replaced")
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            # copystat may have made it read-only, which Windows won't delete.
            with contextlib.suppress(OSError):
                os.chmod(temporary, stat.S_IREAD | stat.S_IWRITE)
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        raise


def _partly_written(data, new, old):
    """Whether data, a file's bytes, is a failed in-place write of new over
    old: the start of new, followed by the rest of old or by nothing."""
    written = len(os.path.commonprefix([data, new]))
    return data != old and written > 0 and data[written:] in (b"", old[written:])


def _write_in_place(path, data):
    with path.open("r+b") as handle:
        handle.write(data)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())


def write_config(
    path,
    current_source,
    new_source,
    backup=None,
    expected=None,
    in_place=True,
    replaceable=None,
):
    """Replace config.py at path, whose text is current_source, with new_source.

    With a backup path, current_source (without the miner password) is kept
    there first. An existing backup is reused when it already holds that
    text, and replaced when it holds current_source or replaceable, a text
    kept elsewhere (see _kept_as); any other one is refused rather than
    overwritten. With
    expected, the file is replaced only while it still reads exactly that,
    checked right before the replacement; otherwise ConfigChangedError is
    raised.
    Without in_place, a file that can't be replaced (EBUSY) isn't written to
    in place either: the OSError is raised. Raises ConfigMigrationError for a
    refused backup and OSError when writing fails, leaving config.py as it
    was. When an in-place write fails and putting the old bytes back fails
    too, it raises ConfigDamagedError, and the backup, if one was given, is
    kept. Returns the bytes written.
    """
    path = Path(path)
    reuse_backup = False
    if backup is not None:
        if backup.is_symlink():
            raise ConfigMigrationError(f"Refusing to use symlinked backup {backup}")
        if backup.exists():
            if not backup.is_file():
                raise ConfigMigrationError(f"Backup path is not a file: {backup}")
            sanitized_source = _redact_miner_password(current_source, path.name)
            try:
                backup_source = backup.read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                raise ConfigMigrationError(
                    f"Refusing to overwrite existing {backup}: it isn't UTF-8 text"
                ) from error
            if backup_source != sanitized_source:
                if not _kept_as(backup_source, current_source) and not _kept_as(
                    backup_source, replaceable
                ):
                    raise ConfigMigrationError(
                        f"Refusing to overwrite existing {backup}: its contents "
                        "do not match the current configuration"
                    )
                # It holds current_source, with some or all of its passwords,
                # or a text kept elsewhere. Replaced in one step, and kept even if writing
                # config.py fails below: it then matches config.py.
                _replace_text(backup, sanitized_source, expected=backup_source)
            reuse_backup = True

    backup_created = False
    if backup is not None and not reuse_backup:
        sanitized_source = _redact_miner_password(current_source, path.name)
        try:
            # Created here, never over a file another writer just made.
            with backup.open("x", encoding="utf-8") as handle:
                backup_created = True
                handle.write(sanitized_source)
            shutil.copystat(path, backup)
        except BaseException:
            # A partly written backup would be refused by the next attempt.
            if backup_created:
                with contextlib.suppress(OSError):
                    backup.unlink(missing_ok=True)
            raise
    mode = stat.S_IMODE(path.stat().st_mode)
    # Written as a text-mode file would: with the platform's line endings.
    data = new_source.replace("\n", os.linesep).encode("utf-8")
    descriptor = None
    temporary = None
    keep_backup = False
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".migrating", dir=path.parent
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = None
            handle.write(data)
        os.chmod(temporary, mode)
        # Checked as late as possible: an editor that doesn't take
        # CONFIG_FILE_MUTEX can still save between this and the replacement.
        if expected is not None and not reads_text(path, expected):
            raise ConfigChangedError(f"{path} changed while it was being saved")
        try:
            os.replace(temporary, path)
        except OSError as error:
            # Docker and Podman reject replacing a directly bind-mounted file
            # with EBUSY. The file itself can still be writable, so fall back
            # to updating that mount in place. Directory mounts continue to
            # use the atomic replacement above.
            if error.errno != errno.EBUSY or not in_place:
                raise
            if expected is not None and not reads_text(path, expected):
                raise ConfigChangedError(f"{path} changed while it was being saved")
            before = path.read_bytes()
            try:
                _write_in_place(path, data)
            except Exception as write_error:
                # Part of data may be on disk already. Put the old bytes back,
                # unless the file holds something else by now.
                try:
                    after = path.read_bytes()
                    restored = not _partly_written(after, data, before)
                    if not restored:
                        _write_in_place(path, before)
                        restored = True
                    elif after != before:
                        keep_backup = True
                except Exception:
                    restored = False
                if not restored:
                    keep_backup = True
                    kept = f"; its earlier text is in {backup}" if backup else ""
                    raise ConfigDamagedError(
                        f"{path} was left partly written ({write_error}){kept}"
                    ) from write_error
                raise
            temporary.unlink()
            temporary = None
    except Exception:
        # Best effort: a failure here must not hide the error being raised.
        with contextlib.suppress(OSError):
            if descriptor is not None:
                os.close(descriptor)
        with contextlib.suppress(OSError):
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            if backup_created and not keep_backup:
                backup.unlink(missing_ok=True)
        raise
    return data


def _call_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def import_binding(node, alias):
    """(level, module, imported name, bound name) for one imported alias.

    `import a.b` binds a to the package a, the same as `import a`.
    """
    if isinstance(node, ast.ImportFrom):
        return (node.level, node.module, alias.name, alias.asname or alias.name)
    if alias.asname:
        return (0, None, alias.name, alias.asname)
    root = alias.name.split(".")[0]
    return (0, None, root, root)


# The imports the migration adds for the names its defaults use.
_MIGRATION_IMPORTS = {
    "logging": (0, None, "logging", "logging"),
    "ColorPalette": (
        0,
        "TwitchChannelPointsMiner.logger",
        "ColorPalette",
        "ColorPalette",
    ),
    "Priority": (
        0,
        "TwitchChannelPointsMiner.classes.Settings",
        "Priority",
        "Priority",
    ),
    "StreamerSource": (
        0,
        "TwitchChannelPointsMiner.classes.Settings",
        "StreamerSource",
        "StreamerSource",
    ),
    "Email": (0, "TwitchChannelPointsMiner.classes.Email", "Email", "Email"),
}


_NESTED_SCOPES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.ClassDef,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def _module_scope_nodes(tree):
    """Yield the nodes of tree that run in, and can bind names of, the module
    namespace: everything except function, lambda, class and comprehension
    bodies. Their names, decorators, defaults, bases and first iterables run
    in the module; a walrus in a comprehension binds there too. Names a
    nested scope declares `global` are yielded as Name stores."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _NESTED_SCOPES) or type(node).__name__ == "TypeAlias":
            children = _enclosing_scope_parts(node)
        else:
            children = list(ast.iter_child_nodes(node))
        if isinstance(node, _NESTED_SCOPES):
            children += [
                ast.Name(id=name, ctx=ast.Store())
                for name in sorted(_assigned_globals(node))
            ]
        stack.extend(children)


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _enclosing_scope_parts(node):
    """The parts of a nested scope that run in, and can bind names of, the
    scope around it: a function's defaults, decorators and annotations, a
    class's decorators, bases and keywords, a comprehension's first iterable
    and its walrus targets, a type alias's name."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        arguments = node.args
        parts = [*arguments.defaults]
        parts += [default for default in arguments.kw_defaults if default]
        parts += getattr(node, "decorator_list", [])
        # Annotations run there too, unless postponed; counting them always
        # only refuses more.
        every_argument = [
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
            *filter(None, (arguments.vararg, arguments.kwarg)),
        ]
        parts += [
            argument.annotation
            for argument in every_argument
            if argument.annotation is not None
        ]
        returns = getattr(node, "returns", None)
        if returns is not None:
            parts.append(returns)
        return parts
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *node.keywords]
    if isinstance(node, _COMPREHENSIONS):
        return [node.generators[0].iter, *_comprehension_walrus_targets(node)]
    if type(node).__name__ == "TypeAlias":
        # The value and type parameters get their own scope.
        return [node.name]
    return list(ast.iter_child_nodes(node))


def _annotation_only_targets(nodes):
    """ids of the Name targets of annotations without a value (`x: int`),
    which declare a name without binding it."""
    return {
        id(node.target)
        for node in nodes
        if isinstance(node, ast.AnnAssign)
        and node.value is None
        and isinstance(node.target, ast.Name)
    }


def _comprehension_walrus_targets(comprehension):
    """The walrus targets in a comprehension that bind in its enclosing
    scope: those in it or in comprehensions nested in it, but not in the
    body of a lambda inside it, which binds its own names. A lambda's
    defaults still run in the comprehension."""
    targets = []
    stack = list(ast.iter_child_nodes(comprehension))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.NamedExpr):
            targets.append(node.target)
        if isinstance(node, _NESTED_SCOPES) and not isinstance(node, _COMPREHENSIONS):
            stack.extend(_enclosing_scope_parts(node))
            continue
        stack.extend(ast.iter_child_nodes(node))
    return targets


def _own_scope_nodes(scope):
    """Yield the nodes that run in scope's own namespace. A nested scope is
    yielded (its name binds here), and only its parts that run here are
    entered."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _NESTED_SCOPES):
            # Its defaults, decorators and the like still run here.
            stack.extend(_enclosing_scope_parts(node))
        else:
            stack.extend(ast.iter_child_nodes(node))


def _names_bound_by(node):
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.id]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [
            alias.asname or alias.name.split(".")[0]
            for alias in node.names
            if alias.name != "*"
        ]
    if isinstance(node, ast.ExceptHandler):
        return [node.name] if node.name else []
    match_star = getattr(ast, "MatchStar", None)
    match_as = getattr(ast, "MatchAs", None)
    match_mapping = getattr(ast, "MatchMapping", None)
    if (match_star and isinstance(node, match_star)) or (
        match_as and isinstance(node, match_as)
    ):
        return [node.name] if node.name else []
    if match_mapping and isinstance(node, match_mapping):
        return [node.rest] if node.rest else []
    return []


def _assigned_globals(scope):
    """Names that scope, or a scope nested in it, declares `global` and also
    binds in that same scope. A declaration alone (`global logging` followed
    only by reads) binds nothing."""
    names = set()
    for inner in ast.walk(scope):
        if not isinstance(inner, _NESTED_SCOPES):
            continue
        own = list(_own_scope_nodes(inner))
        declared = {
            name for node in own if isinstance(node, ast.Global) for name in node.names
        }
        if not declared:
            continue
        declared_only = _annotation_only_targets(own)
        bound = {
            name
            for node in own
            if id(node) not in declared_only
            for name in _names_bound_by(node)
        }
        # A walrus in a comprehension binds in the enclosing function.
        bound |= {
            target.id
            for comprehension in own
            if isinstance(comprehension, _COMPREHENSIONS)
            for target in _comprehension_walrus_targets(comprehension)
        }
        names |= declared & bound
    return names


def rebound_names(tree, expected=None, module_scope=False):
    """Names the config binds other than with the import that should bind them.

    expected maps a bound name to the import binding (see import_binding) a
    reference to it relies on; it defaults to the imports the migration adds.
    For those names only a top-level import with exactly that binding counts
    as fine; for other names, any plain (unaliased) top-level import does.
    Every other binding counts: an assignment, an alias, an import of the
    same name from elsewhere (`from ...entities import Streamer` binds the
    module), a wildcard import from another module, an import inside a
    function, a parameter, a loop or `match`
    target, a type parameter... Such a name may not be that import where a
    written reference runs, so the migration leaves defaults using it out
    (the class's own default applies) and the dashboard refuses the edit.

    The migration writes into calls that can sit in any scope, so by default
    every binding in the file counts. With module_scope=True only bindings in
    the module namespace count (an import under `if` or `try` is top-level
    there): the dashboard writes only into top-level assignments, which a
    function's local names can't shadow.
    """
    if expected is None:
        expected = _MIGRATION_IMPORTS
    nodes: Iterable[ast.AST]
    if module_scope:
        nodes = list(_module_scope_nodes(tree))
        top_level = {
            id(node) for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom))
        }
    else:
        nodes = ast.walk(tree)
        top_level = {
            id(node)
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
        }
    nodes = list(nodes)
    # An annotation without a value binds nothing in the module, but in a
    # function it makes the name local, so a reference written there would
    # raise UnboundLocalError. Only module-level ones are skipped.
    declared_only = _annotation_only_targets(
        nodes if module_scope else _module_scope_nodes(tree)
    )
    # The dashboard passes the module only up to the statement it edits. An
    # exact import directly in that body, below a wildcard, binds the name
    # again before the statement runs, so the wildcard doesn't count for it.
    # Maps each name to the position of its last exact import.
    exact_after = {}
    if module_scope:
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    binding = import_binding(node, alias) if alias.name != "*" else None
                    if binding and expected.get(binding[3]) == binding:
                        exact_after[binding[3]] = (node.lineno, node.col_offset)
    names: set[str] = set()
    for node in nodes:
        if id(node) in declared_only:
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    # A wildcard can bind any name (a package's wildcard
                    # binds its loaded submodules), so only one from the
                    # expected module is known to bind the expected object,
                    # or one followed by the expected import.
                    # Only `from ... import *` parses, so node is an ImportFrom.
                    wildcard = cast(ast.ImportFrom, node)
                    names.update(
                        bound
                        for bound, binding in expected.items()
                        if binding[:2] != (wildcard.level, wildcard.module)
                        and exact_after.get(bound, (0, 0))
                        <= (node.lineno, node.col_offset)
                    )
                    continue
                binding = import_binding(node, alias)
                bound = binding[3]
                if id(node) not in top_level:
                    names.add(bound)
                elif bound in expected:
                    if binding != expected[bound]:
                        names.add(bound)
                elif alias.asname is not None:
                    names.add(bound)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.ExceptHandler,
                ast.MatchAs,
                ast.MatchStar,
            ),
        ) or type(node).__name__ in ("TypeVar", "ParamSpec", "TypeVarTuple"):
            name = getattr(node, "name", None)
            if name:
                names.add(name)
    return names


def _position(node):
    return (node.lineno, node.col_offset)


def _end_position(node):
    return (node.end_lineno, node.end_col_offset)


def _class_binding_events(nodes, parents):
    """(position, name, bound, node) for each binding (bound is True) and
    deletion (False) among a class body's nodes, at the point it takes effect:
    when its statement ends (`x = f(x)` reads x first), but a loop or `with`
    target before the body, a walrus as it's evaluated, and an `except` name
    only for its handler. The position is None when it can't be placed."""

    def takes_effect(node):
        child, parent = node, parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.For, ast.AsyncFor)) and child is parent.target:
                return _end_position(parent.iter)
            if isinstance(parent, ast.withitem):
                return _end_position(child)
            if isinstance(parent, ast.NamedExpr) and child is parent.target:
                return _end_position(parent)
            if isinstance(parent, ast.stmt):
                return _end_position(parent)
            child, parent = parent, parents.get(parent)
        return None

    # `x: int` without a value binds nothing.
    declared_only = _annotation_only_targets(nodes)
    for node in nodes:
        if not hasattr(node, "lineno"):
            # A name a method declares global: a module binding.
            continue
        if id(node) in declared_only:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            yield takes_effect(node), node.id, True, node
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Del):
            yield takes_effect(node), node.id, False, node
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    name = import_binding(node, alias)[3]
                    yield _end_position(node), name, True, node
        elif isinstance(node, ast.ExceptHandler) and node.name:
            yield _end_position(node.type), node.name, True, node
            yield _end_position(node), node.name, False, node
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield _end_position(node), node.name, True, node
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            yield _end_position(node), node.name, True, node
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield _end_position(node), node.rest, True, node


def _loops_around(node, parents):
    """The loops whose every iteration runs node: all of a while loop, a for
    loop but its iterable."""
    loops = set()
    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, ast.While) or (
            isinstance(parent, (ast.For, ast.AsyncFor)) and child is not parent.iter
        ):
            loops.add(parent)
        child, parent = parent, parents.get(parent)
    return loops


def _class_rebinds_after_reading(tree):
    """Names a class body may read in its own namespace while it doesn't hold
    them, though it binds them there itself (other than with the import the
    migration adds): before its first binding, after a `del`, or in a loop
    that deletes them. That read means the class's own binding, which a module
    import above would only supply wrongly. Source order stands in for the
    order they run in."""
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        body = ast.Module(body=node.body, type_ignores=[])
        nodes = list(_module_scope_nodes(body))
        parents: dict[ast.AST, ast.AST] = {}
        for parent in nodes:
            for child in ast.iter_child_nodes(parent):
                parents.setdefault(child, parent)
        # Type alias values and type parameter bounds get their own scope,
        # but it reads the class namespace first too.
        reading = list(nodes)
        for child in nodes:
            if type(child).__name__ == "TypeAlias":
                reading.extend(ast.walk(child.value))
            for parameter in getattr(child, "type_params", None) or ():
                reading.extend(ast.walk(parameter))
        reads: dict[str, list[ast.Name]] = {}
        for child in reading:
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                reads.setdefault(child.id, []).append(child)
        # name: [(position, bound, node)], see _class_binding_events.
        changes: dict[str, list[tuple[Any, bool, ast.AST]]] = {}
        for position, name, bound, child in _class_binding_events(nodes, parents):
            if name in reads:
                changes.setdefault(name, []).append((position, bound, child))
        for name in reads.keys() & rebound_names(body, module_scope=True):
            events = changes.get(name, [])
            if any(position is None for position, _, _ in events):
                names.add(name)
                continue
            # A deletion in a loop leaves the name unbound for any read in
            # that loop's next iteration.
            deleting = set()
            for _, bound, child in events:
                if not bound:
                    deleting |= _loops_around(child, parents)
            timeline = sorted(
                [(_position(read), 0, read) for read in reads[name]]
                + [(position, 1, bound) for position, bound, _ in events],
                key=lambda event: event[:2],
            )
            # A change's value is its bound flag; a read's is the Name.
            held: bool | ast.Name = False
            for _, is_change, value in timeline:
                if is_change:
                    held = value
                elif not held or deleting & _loops_around(value, parents):
                    names.add(name)
                    break
    return names


def late_import_repair(source, names, source_name="config.py"):
    """Repair a config an earlier migration left with imports below their use.

    Before #327 the migration could add an import below the statement it had
    just written a reference into, so loading such a config raises NameError
    for that name. Pass only names loading source actually raised NameError
    for: whether code runs while a module loads can't be told from its source.

    Returns source with the import of each name added below the module
    header, in the order given, where no other code runs before them. Returns
    None when a name isn't one the migration imports, the config has no
    top-level import of exactly that binding, or it binds the name in the
    module some other way, or a class reads the name in its own body and binds
    it there too. The imports further down stay: they bind the
    same objects again.
    """
    tree = ast.parse(source, filename=source_name)
    # Each top-level statement binding exactly what the migration imports, as
    # it is written: `import logging.config` binds logging too, but code above
    # it may also read logging.config, so that's the statement to repeat.
    # import_binding(...): [statement]
    imports: dict[tuple[int, str | None, str, str], list[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                binding = import_binding(node, alias)
                statement = (
                    f"import {alias.name}"
                    if isinstance(node, ast.Import)
                    else f"from {'.' * node.level}{node.module or ''} import "
                    f"{alias.name}"
                )
                statements = imports.setdefault(binding, [])
                if statement not in statements:
                    statements.append(statement)
    rebound = rebound_names(tree, module_scope=True) | _class_rebinds_after_reading(
        tree
    )
    # rebound_names lets an exact import below a wildcard rebind the name, as
    # the dashboard needs; here the wildcard may have bound it for the use
    # above that import, so any wildcard from another module counts.
    for node in _module_scope_nodes(tree):
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "*" for alias in node.names
        ):
            rebound |= {
                bound
                for bound, binding in _MIGRATION_IMPORTS.items()
                if binding[:2] != (node.level, node.module)
            }
    statements = []
    for name in names:
        binding = _MIGRATION_IMPORTS.get(name)
        if binding is None or binding not in imports or name in rebound:
            return None
        statements.extend(imports[binding])
    edit = _import_edit(source, _line_start_offsets(source), tree, 0, statements)
    try:
        return _checked_output(_apply_edits(source, [edit]), source_name)
    except GeneratedConfigError:
        return None


def _uses_any(value, names):
    """Whether a default's source reads any of names."""
    return any(
        isinstance(node, ast.Name) and node.id in names
        for node in ast.walk(ast.parse(value, mode="eval"))
    )


def _uses_any_of(values, names):
    return any(_uses_any(value, names) for value in values)


def _find_calls(tree, name):
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node.func) == name
    ]


def _source(source, node):
    value = ast.get_source_segment(source, node)
    if value is None:
        raise ConfigMigrationError("Unable to preserve a configuration expression")
    return value


def _is_runner_import(node):
    return (
        isinstance(node, ast.ImportFrom)
        and node.module == "TwitchChannelPointsMiner"
        and any(alias.name == "TwitchChannelPointsMiner" for alias in node.names)
    )


def _render_dict(
    source,
    call,
    positional_names=(),
    ignore_args=False,
    default_entries=(),
    skip_names=(),
):
    if not ignore_args and len(call.args) > len(positional_names):
        raise ConfigMigrationError(
            f"Too many positional arguments in {_call_name(call.func)}()"
        )
    entries = (
        []
        if ignore_args
        else [
            (name, _source(source, value))
            for name, value in zip(positional_names, call.args)
        ]
    )
    for keyword in call.keywords:
        if keyword.arg is None:
            raise ConfigMigrationError("Expanded **kwargs cannot be converted safely")
        if keyword.arg in skip_names:
            continue
        entries.append((keyword.arg, _source(source, keyword.value)))
    existing_names = {name for name, _ in entries}
    entries.extend(
        (name, value) for name, value in default_entries if name not in existing_names
    )
    if not entries:
        return "{}"
    body = "\n".join(f"    {name!r}: {value}," for name, value in entries)
    return "{\n" + body + "\n}"


def _undefined_names(source, source_name):
    tree = ast.parse(source, filename=source_name)
    loaded = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    defined = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
    }
    for node in tree.body:
        if isinstance(node, ast.Import):
            defined.update(
                alias.asname or alias.name.split(".")[0] for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            defined.update(alias.asname or alias.name for alias in node.names)
    return sorted(loaded - defined - set(dir(builtins)))


def convert_runner_source(source, source_name="run.py"):
    try:
        tree = ast.parse(source, filename=source_name)
    except SyntaxError as error:
        raise ConfigMigrationError(f"Cannot parse {source_name}: {error}") from error

    constructors = _find_calls(tree, "TwitchChannelPointsMiner")
    mines = _find_calls(tree, "mine")
    analytics = _find_calls(tree, "analytics")
    if len(constructors) != 1 or len(mines) != 1 or len(analytics) > 1:
        raise ConfigMigrationError(
            "Expected exactly one TwitchChannelPointsMiner() and mine() call, "
            "and at most one analytics() call"
        )

    mine = mines[0]
    if len(mine.args) > 1:
        raise ConfigMigrationError("mine() has more than one positional argument")
    streamers_keywords = [
        keyword for keyword in mine.keywords if keyword.arg == "streamers"
    ]
    if mine.args and streamers_keywords:
        raise ConfigMigrationError("mine() gets streamers twice")
    if mine.args:
        streamers = _source(source, mine.args[0])
    elif streamers_keywords:
        # run_config() passes STREAMERS positionally, so keeping the keyword in
        # MINE_CONFIG would raise "multiple values for argument 'streamers'".
        streamers = _source(source, streamers_keywords[0].value)
    else:
        streamers = "[]"
    imports = [
        _source(source, node)
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and not _is_runner_import(node)
    ]
    has_streamer_source_import = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "TwitchChannelPointsMiner.classes.Settings"
        and any(
            alias.name == "StreamerSource" and alias.asname is None
            for alias in node.names
        )
        for node in tree.body
    )
    if not has_streamer_source_import:
        imports.append(
            "from TwitchChannelPointsMiner.classes.Settings import StreamerSource"
        )
    mine_config = _render_dict(
        source, mine, ignore_args=True, skip_names=("streamers",)
    )
    output = [
        "# -*- coding: utf-8 -*-",
        f"# Automatically converted from {source_name}; review before editing.",
        "",
        *imports,
        "",
        "MINER_CONFIG = "
        + _render_dict(
            source,
            constructors[0],
            ("username",),
            default_entries=(
                (
                    "streamer_source_priority",
                    "[StreamerSource.STREAMERS, StreamerSource.FOLLOWERS, "
                    "StreamerSource.CATEGORIES, StreamerSource.BADGES, "
                    "StreamerSource.WILDCARD_CATEGORIES]",
                ),
            ),
        ),
        "",
        f"STREAMERS = {streamers}",
        "",
        f"MINE_CONFIG = {mine_config}",
        "",
        "ANALYTICS_CONFIG = "
        + (_render_dict(source, analytics[0]) if analytics else "None"),
        "",
    ]
    converted = "\n".join(output)
    undefined = _undefined_names(converted, source_name)
    if undefined:
        names = ", ".join(undefined)
        raise ConfigMigrationError(
            f"Cannot convert {source_name}: configuration references names that "
            f"are not imported: {names}"
        )
    return converted


def convert_runner(runner_path, config_path):
    runner = Path(runner_path)
    config = Path(config_path)
    backup = runner.with_name(runner.name + ".bak")
    if config.exists():
        raise ConfigMigrationError(f"Refusing to overwrite existing {config}")
    if backup.exists():
        raise ConfigMigrationError(f"Refusing to overwrite existing {backup}")
    converted = convert_runner_source(
        runner.read_text(encoding="utf-8"), source_name=runner.name
    )
    config.parent.mkdir(parents=True, exist_ok=True)
    temporary = config.with_name(config.name + ".migrating")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
            config_file.write(converted)
        os.replace(temporary, config)
        os.chmod(config, 0o600)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    marker = config.with_name(".converted-from-run-py")
    try:
        digest = hashlib.sha256(runner.read_bytes()).hexdigest()
        marker.write_text(
            f"source={runner.resolve()}\nsha256={digest}\n", encoding="utf-8"
        )
        try:
            runner.rename(backup)
        except OSError as error:
            # A run.py bind-mounted as a single file (EBUSY) or from a
            # read-only mount (EROFS) can't be renamed. The converted config
            # is complete and takes precedence on every later start, so keep
            # it and leave the original where it is.
            if error.errno not in (errno.EBUSY, errno.EROFS, errno.EXDEV):
                raise
    except Exception:
        marker.unlink(missing_ok=True)
        config.unlink(missing_ok=True)
        raise
    return config
