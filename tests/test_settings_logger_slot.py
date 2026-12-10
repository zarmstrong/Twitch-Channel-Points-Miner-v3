"""Settings.logger is a plain class attribute, not a slot (#532)."""

import subprocess
import sys
import textwrap
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.Drop import Drop
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.NotificationError import notification_prefix
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
)
from tests.test_entities import drop_data

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def unset_logger(monkeypatch):
    monkeypatch.delattr(Settings, "logger", raising=False)


def test_logger_is_not_a_slot():
    assert "logger" not in Settings.__slots__


def test_fresh_import_has_no_logger_until_assigned():
    # A fresh interpreter: conftest's autouse fixture has already replaced
    # whatever the import left on the class in this process.
    code = textwrap.dedent("""
        from TwitchChannelPointsMiner.classes.NotificationError import (
            notification_prefix,
        )
        from TwitchChannelPointsMiner.classes.Settings import Settings
        from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
            TwitchChannelPointsMiner,
        )

        assert "logger" not in vars(Settings), vars(Settings).get("logger")
        assert not hasattr(Settings, "logger")
        assert TwitchChannelPointsMiner._daily_report_enabled() is False
        assert notification_prefix() == ""
        print("ok")
        """)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_unset_logger_leaves_no_member_descriptor(unset_logger):
    assert not isinstance(vars(Settings).get("logger"), types.MemberDescriptorType)


def test_unset_logger_is_absent(unset_logger):
    with pytest.raises(AttributeError):
        Settings.logger
    assert not hasattr(Settings, "logger")
    assert getattr(Settings, "logger", None) is None


def test_daily_report_is_off_while_logger_is_unset(unset_logger):
    assert TwitchChannelPointsMiner._daily_report_enabled() is False


def test_notification_prefix_is_empty_while_logger_is_unset(unset_logger):
    assert notification_prefix() == ""


@pytest.mark.parametrize(
    "build, expected",
    [
        (lambda: Drop(drop_data()), "Reward (Badge) 0/100 (0%)"),
        (lambda: Stream(), "None"),
    ],
)
def test_entity_str_needs_the_logger(unset_logger, build, expected):
    entity = build()
    with pytest.raises(AttributeError):
        str(entity)

    Settings.logger = SimpleNamespace(less=True)
    assert str(entity) == expected
