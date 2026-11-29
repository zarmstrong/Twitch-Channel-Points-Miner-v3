"""The Config tab's stream source switches show what the miner runs (#419)."""

import json
import logging
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
    _normalize_streamer_source_priority,
)
from TwitchChannelPointsMiner.classes.Settings import StreamerSource
from TwitchChannelPointsMiner.config_editor import (
    ConfigEditError,
    migrate_web_config,
    read_managed_web_config,
    update_managed_web_config,
)
from tests.test_web_config import _edited_config, _executed_config

_PRIORITY = "[StreamerSource.STREAMERS, StreamerSource.CATEGORIES]"
_ORDER = ["badges", "streamers", "followers", "categories", "wildcard_categories"]


def _priority(*members):
    return "[" + ", ".join(f"StreamerSource.{member}" for member in members) + "]"


def _running_order(config):
    """The sources the miner runs, in the order it gives them watch slots."""
    executed = _executed_config(config)
    miner_config = executed["MINER_CONFIG"]
    mine = executed["MINE_CONFIG"]
    configured = miner_config.get("streamer_source_priority")
    followers_listed = TwitchChannelPointsMiner._followers_source_enabled(
        SimpleNamespace(
            configured_source_priority=(
                list(configured) if isinstance(configured, (list, tuple)) else None
            )
        )
    )
    running = {
        StreamerSource.STREAMERS: True,
        StreamerSource.FOLLOWERS: followers_listed and mine.get("followers", False),
        StreamerSource.CATEGORIES: True,
        StreamerSource.BADGES: mine.get("auto_mine_badge_drops", False),
        StreamerSource.WILDCARD_CATEGORIES: mine.get("wildcard_categories", False),
    }
    return [
        source
        for source in _normalize_streamer_source_priority(configured)
        if running[source]
    ]


@pytest.mark.parametrize(
    "priority",
    [_priority("FOLLOWERS"), _priority("BADGES"), "[]", "None"],
    ids=["followers-only", "badges-only", "empty", "none"],
)
def test_streamers_and_categories_show_on_whatever_the_list_says(tmp_path, priority):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (_PRIORITY, priority),
        ('"categories": ["alpha", "beta"]', '"categories": []'),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["streamers"] is True
    assert result["sources"]["categories"] is True
    assert result["always_on_sources"] == ["streamers", "categories"]


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "left-out"])
def test_badges_and_wildcard_follow_their_own_setting(tmp_path, listed):
    config = tmp_path / "config.py"
    members = ("STREAMERS", "CATEGORIES", "BADGES", "WILDCARD_CATEGORIES")
    _edited_config(
        config,
        (_PRIORITY, _priority(*(members if listed else members[:2]))),
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": True,\n    "wildcard_categories": True,',
        ),
    )

    sources = read_managed_web_config(config)["sources"]

    assert sources["badges"] is True
    assert sources["wildcard_categories"] is True


@pytest.mark.parametrize(
    "priority, shown",
    [
        (_priority("STREAMERS", "FOLLOWERS"), True),
        (_priority("STREAMERS"), False),
        ("[]", True),
        ("None", True),
        ('["FOLLOWERS"]', False),
    ],
    ids=["listed", "left-out", "empty", "none", "no-members"],
)
def test_followers_shows_what_the_miner_runs(tmp_path, priority, shown):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (_PRIORITY, priority),
        ('"followers": False,', '"followers": True,'),
    )

    sources = read_managed_web_config(config)["sources"]

    assert sources["followers"] is shown
    assert (StreamerSource.FOLLOWERS in _running_order(config)) is shown


@pytest.mark.parametrize("name", ["streamers", "categories"])
@pytest.mark.parametrize("with_order", [False, True], ids=["toggle", "order"])
def test_save_refuses_to_turn_off_an_always_on_source(tmp_path, name, with_order):
    config = tmp_path / "config.py"
    before = _edited_config(config)
    payload = {"action": "update_sources", "values": {name: False}}
    if with_order:
        payload["order"] = _ORDER

    with pytest.raises(ConfigEditError, match="can't be turned off"):
        update_managed_web_config(config, payload)

    assert config.read_bytes() == before


def test_ordered_save_writes_always_on_sources_where_they_were_dragged(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, _priority("BADGES")))

    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": {
                "streamers": True,
                "followers": False,
                "categories": True,
                "badges": True,
                "wildcard_categories": False,
            },
            "order": _ORDER,
        },
    )

    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert priority == [
        StreamerSource.BADGES,
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
    ]


@pytest.mark.parametrize(
    "priority",
    [
        _priority("BADGES"),
        _priority("WILDCARD_CATEGORIES", "FOLLOWERS"),
        _priority("CATEGORIES", "BADGES"),
        _priority("FOLLOWERS", "STREAMERS"),
    ],
)
@pytest.mark.parametrize(
    "values",
    [{"followers": True}, {"badges": True}, {"wildcard_categories": False}],
)
def test_toggle_keeps_the_order_the_miner_runs_sources_in(tmp_path, priority, values):
    # The save adds a left-out Streamers or Categories to the list. The
    # miner runs the same sources in the same order as it does after the
    # toggle without that addition.
    flags = (
        ('"followers": False,', '"followers": True,'),
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": True,\n    "wildcard_categories": True,',
        ),
    )
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, priority), *flags)
    members = {
        "followers": "FOLLOWERS",
        "badges": "BADGES",
        "wildcard_categories": "WILDCARD_CATEGORIES",
    }
    toggled = [item.split(".")[1] for item in priority.strip("[]").split(", ")]
    for name, enabled in values.items():
        if enabled and members[name] not in toggled:
            toggled.append(members[name])
        elif not enabled:
            toggled = [item for item in toggled if item != members[name]]
    reference = tmp_path / "reference.py"
    _edited_config(reference, (_PRIORITY, _priority(*toggled)), *flags)
    if values.get("wildcard_categories") is False:
        reference.write_text(
            reference.read_text(encoding="utf-8").replace(
                '"wildcard_categories": True', '"wildcard_categories": False'
            ),
            encoding="utf-8",
        )

    update_managed_web_config(config, {"action": "update_sources", "values": values})

    assert _running_order(config) == _running_order(reference)
    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert StreamerSource.STREAMERS in priority
    assert StreamerSource.CATEGORIES in priority


@pytest.mark.parametrize("name", ["streamers", "categories"])
def test_legacy_web_config_turning_an_always_on_source_off_keeps_it(
    tmp_path, caplog, name
):
    config = tmp_path / "config.py"
    _edited_config(config)
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {name: False, "followers": True}}), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING):
        migrate_web_config(config)

    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert StreamerSource.STREAMERS in priority
    assert StreamerSource.CATEGORIES in priority
    assert StreamerSource.FOLLOWERS in priority
    assert read_managed_web_config(config)["sources"][name] is True
    assert any(
        record.levelno == logging.WARNING
        and f"the {name} stream source" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "replacement",
    [
        (_PRIORITY, "SOURCES"),
        (
            _PRIORITY + ",\n",
            _PRIORITY + ",\n"
            '    **{"streamer_source_priority": [StreamerSource.BADGES]},\n',
        ),
    ],
    ids=["variable", "unpacking"],
)
def test_switches_are_read_only_when_the_save_would_refuse(tmp_path, replacement):
    config = tmp_path / "config.py"
    _edited_config(config, replacement)
    if replacement[1] == "SOURCES":
        source = config.read_text(encoding="utf-8")
        config.write_text(
            source.replace(
                "MINER_CONFIG = {", f"SOURCES = {_PRIORITY}\nMINER_CONFIG = {{"
            ),
            encoding="utf-8",
        )

    assert read_managed_web_config(config)["sources_editable"] is False
    with pytest.raises(ConfigEditError, match="streamer_source_priority"):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {"badges": True}}
        )


def test_switches_are_editable_for_a_plain_list(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(config)

    assert read_managed_web_config(config)["sources_editable"] is True


def test_a_repeated_member_is_one_row(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, _priority("BADGES", "STREAMERS", "BADGES")))

    assert read_managed_web_config(config)["source_order"] == [
        "badges",
        "streamers",
        "followers",
        "categories",
        "wildcard_categories",
    ]
