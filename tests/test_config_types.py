"""The TypedDicts in config_types.py match what config_editor.py produces and
reads, and the opt-in type check's module list stays valid."""

import ast
import inspect
import tomllib
import typing
from pathlib import Path

import TwitchChannelPointsMiner.config_editor as config_editor
from TwitchChannelPointsMiner.config_types import (
    ConfigAction,
    ConfigUpdatePayload,
    ManagedCategorySettings,
    ManagedHistorySettings,
    ManagedLoggingSettings,
    ManagedLoginSettings,
    ManagedNotification,
    ManagedStreamer,
    ManagedUpdateSettings,
    ManagedWebConfig,
    NotificationProvider,
    NotificationSchema,
    SourceName,
    WebOverrideNotification,
    WebOverrides,
)

ROOT = Path(__file__).resolve().parent.parent


def keys(typed_dict):
    return set(typed_dict.__required_keys__ | typed_dict.__optional_keys__)


def write_config(path):
    path.write_text(
        """\
import logging
from TwitchChannelPointsMiner.classes.Discord import Discord
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer, StreamerSettings
from TwitchChannelPointsMiner.logger import LoggerSettings

MINER_CONFIG = {
    "username": "example",
    "logger_settings": LoggerSettings(
        discord=Discord(webhook_api="https://secret.example/hook", events=[]),
    ),
}
STREAMERS = [Streamer("one", settings=StreamerSettings(favorite=True)), "two"]
MINE_CONFIG = {"categories": ["alpha"]}
ANALYTICS_CONFIG = None
""",
        encoding="utf-8",
    )


def test_managed_web_config_matches_what_the_editor_returns(tmp_path):
    config = tmp_path / "config.py"
    write_config(config)

    data = config_editor.read_managed_web_config(config)

    assert set(data) == keys(ManagedWebConfig)
    for streamer in data["streamers"]:
        assert set(streamer) == keys(ManagedStreamer)
    assert set(data["category"]) == keys(ManagedCategorySettings)
    assert set(data["logging"]) == keys(ManagedLoggingSettings)
    assert set(data["updates"]) == keys(ManagedUpdateSettings)
    assert set(data["login"]) == keys(ManagedLoginSettings)
    assert set(data["history"]) == keys(ManagedHistorySettings)
    assert set(data["notifications"]) == set(typing.get_args(NotificationProvider))
    for notification in data["notifications"].values():
        assert set(notification) == keys(ManagedNotification)
    assert set(data["notification_schemas"]) == set(
        typing.get_args(NotificationProvider)
    )
    for schema in data["notification_schemas"].values():
        assert set(schema) == keys(NotificationSchema)
    assert set(data["sources"]) == set(typing.get_args(SourceName))
    assert set(data["source_order"]) == set(typing.get_args(SourceName))


def test_closed_value_sets_match_the_editor():
    assert set(typing.get_args(SourceName)) == config_editor.SOURCE_NAMES
    assert set(typing.get_args(NotificationProvider)) == set(
        config_editor.NOTIFICATION_SCHEMAS
    )


def _function(name):
    tree = ast.parse(inspect.getsource(config_editor))
    return next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def _keys_read_from(function, variable):
    """String keys the function reads from ``variable``: ``variable["key"]``,
    ``variable.get("key")`` and ``"key" in variable``."""
    found = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == variable
            and isinstance(node.slice, ast.Constant)
        ):
            found.add(node.slice.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == variable
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            found.add(node.args[0].value)
        elif (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.ops[0], ast.In)
            and isinstance(node.comparators[0], ast.Name)
            and node.comparators[0].id == variable
        ):
            found.add(node.left.value)
    return found


def test_config_action_lists_every_action_the_editor_accepts():
    accepted = set()
    for node in ast.walk(_function("_update_managed_web_config")):
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "action"
        ):
            for comparator in node.comparators:
                if isinstance(comparator, ast.Constant):
                    accepted.add(comparator.value)
                elif isinstance(comparator, ast.Set):
                    accepted.update(item.value for item in comparator.elts)

    assert accepted == set(typing.get_args(ConfigAction))


def test_config_update_payload_lists_every_key_the_editor_reads():
    read = _keys_read_from(
        _function("_update_managed_web_config"), "payload"
    ) | _keys_read_from(_function("_source_payload"), "payload")

    assert read == keys(ConfigUpdatePayload)
    assert ConfigUpdatePayload.__required_keys__ == {"action"}


def test_web_overrides_lists_every_key_the_migration_reads():
    migrate = _function("migrate_web_config")
    actions = next(
        node.value
        for node in ast.walk(migrate)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "actions"
            for target in node.targets
        )
    )
    read = _keys_read_from(migrate, "overrides") | {key.value for key in actions.keys}

    assert read == keys(WebOverrides)
    assert _keys_read_from(migrate, "update") == keys(WebOverrideNotification)


def test_type_check_modules_exist_and_mypy_is_pinned():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    files = pyproject["tool"]["mypy"]["files"]

    assert files
    for name in files:
        assert (ROOT / name).is_file(), name
    requirements = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert any(
        line.startswith("mypy==") for line in requirements.splitlines()
    ), "requirements-dev.txt must pin mypy for the Type check workflow"
