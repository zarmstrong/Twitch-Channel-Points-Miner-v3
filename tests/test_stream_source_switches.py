"""The Config tab's stream source switches show what the miner runs (#419).

Each source has its own MINE_CONFIG setting, and streamer_source_priority
sets only the order (#443).
"""

import importlib
import json
import logging
import re
import threading
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner import runner

from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
    _normalize_streamer_source_priority,
)
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Settings import Settings, StreamerSource
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.config_migration import CONFIG_VERSION
from TwitchChannelPointsMiner.config_editor import (
    SOURCE_ENUM_BY_NAME,
    ConfigEditError,
    migrate_web_config,
    read_managed_web_config,
    update_managed_web_config,
)
from tests.test_web_config import _edited_config, _executed_config
from tests.test_wildcard_categories import FakeTwitch, _bare_miner

# The package exports the class under the module's name.
miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)

_PRIORITY = "[StreamerSource.STREAMERS, StreamerSource.CATEGORIES]"
_ORDER = ["badges", "streamers", "followers", "categories", "wildcard_categories"]


def _priority(*members):
    return "[" + ", ".join(f"StreamerSource.{member}" for member in members) + "]"


def _running_order(config):
    """The sources the miner runs, in the order it gives them watch slots.

    test_switches_match_what_startup_loads checks the on/off part against
    the real startup.
    """
    executed = _executed_config(config)
    mine = executed["MINE_CONFIG"]
    running = {
        StreamerSource.STREAMERS: mine.get("streamers_enabled", True) is True,
        StreamerSource.FOLLOWERS: mine.get("followers") is True,
        StreamerSource.CATEGORIES: mine.get("categories_enabled", True) is True,
        StreamerSource.BADGES: mine.get("auto_mine_badge_drops") is True,
        StreamerSource.WILDCARD_CATEGORIES: mine.get("wildcard_categories") is True,
    }
    configured = executed["MINER_CONFIG"].get("streamer_source_priority")
    return [
        source
        for source in _normalize_streamer_source_priority(configured)
        if running[source]
    ]


class _Loaded(Exception):
    """Raised once startup has built its streamers."""


def _started(monkeypatch, config, category_lookups=None):
    """Run the miner's startup on config.py up to the streamer load.

    Returns the miner, the usernames it loaded, and whether it asked Twitch
    for the followed channels. category_lookups, when given, gets the
    category lists the startup looked up campaigns for.
    """
    executed = _executed_config(config)
    mine = executed["MINE_CONFIG"]
    monkeypatch.setattr(miner_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "_TwitchChannelPointsMiner__start_history_journal",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "_TwitchChannelPointsMiner__list_history_streamers",
        lambda self: None,
    )
    twitch = FakeTwitch(eligible_categories=[], wildcard_categories=[])
    followers_calls = []

    def get_followers(order=None):
        followers_calls.append(order)
        return ["followed"]

    loaded = []

    def initialize(streamers):
        loaded.extend(streamer.username for streamer in streamers)
        raise _Loaded()

    twitch.get_followers = get_followers
    if category_lookups is not None:
        lookup = twitch.filter_categories_with_active_drops

        def filter_categories(categories, *args, **kwargs):
            category_lookups.append(list(categories))
            return lookup(categories, *args, **kwargs)

        twitch.filter_categories_with_active_drops = filter_categories
    twitch.login = lambda: None
    twitch.initialize_streamers_context = initialize
    miner = _bare_miner(twitch)
    miner.running = False
    miner.session_id = "test-session"
    miner.claim_drops_startup = False
    miner.watch_streak_cache = None
    priority = executed["MINER_CONFIG"].get("streamer_source_priority")
    miner.configured_source_priority = (
        list(priority) if isinstance(priority, (list, tuple)) else None
    )
    with pytest.raises(_Loaded):
        miner.run(
            streamers=executed["STREAMERS"],
            categories=mine["categories"],
            drop_badge_catalog=False,
            **{
                key: mine[key]
                for key in (
                    "streamers_enabled",
                    "followers",
                    "followers_watch_streak",
                    "categories_enabled",
                    "auto_mine_badge_drops",
                    "wildcard_categories",
                )
                if key in mine
            },
        )
    return miner, sorted(loaded), bool(followers_calls)


@pytest.mark.parametrize(
    "priority, flags",
    [
        (_PRIORITY, {"followers": "True"}),
        ('["FOLLOWERS"]', {"followers": "True"}),
        (_priority("BADGES"), {"auto_mine_badge_drops": "1"}),
        (_PRIORITY, {"auto_mine_badge_drops": "True", "wildcard_categories": "True"}),
        ("None", {"followers": "False"}),
        ("[]", {"followers": "True", "auto_mine_badge_drops": "True"}),
        (_priority("FOLLOWERS", "STREAMERS"), {"wildcard_categories": "False"}),
        (_PRIORITY, {"streamers_enabled": "False"}),
        ("[]", {"streamers_enabled": "False", "followers": "True"}),
        (_PRIORITY, {"categories_enabled": "False"}),
        ("None", {"streamers_enabled": "True", "categories_enabled": "True"}),
    ],
)
def test_switches_match_what_startup_loads(tmp_path, monkeypatch, priority, flags):
    config = tmp_path / "config.py"
    flags = {"followers": "False", "auto_mine_badge_drops": "False", **flags}
    _edited_config(
        config,
        (_PRIORITY, priority),
        (
            '    "followers": False,\n',
            "".join(
                f'    "{key}": {value},\n'
                for key, value in flags.items()
                if key != "auto_mine_badge_drops"
            ),
        ),
        (
            '"auto_mine_badge_drops": False,',
            f'"auto_mine_badge_drops": {flags["auto_mine_badge_drops"]},',
        ),
    )
    sources = read_managed_web_config(config)["sources"]
    category_lookups = []

    miner, loaded, asked_for_followers = _started(monkeypatch, config, category_lookups)

    assert ({"one", "two"} <= set(loaded)) is sources["streamers"]
    assert not ({"one", "two"} & set(loaded)) or sources["streamers"]
    # The config's categories are looked up only while the source is on.
    assert bool(category_lookups) is sources["categories"]
    assert miner.categories_enabled is sources["categories"]
    assert sources["followers"] is asked_for_followers
    assert ("followed" in loaded) is sources["followers"]
    assert sources["badges"] is miner.auto_mine_badge_drops
    assert sources["wildcard_categories"] is miner.wildcard_categories


@pytest.mark.parametrize(
    "priority",
    [_priority("FOLLOWERS"), _priority("BADGES"), "[]", "None"],
    ids=["followers-only", "badges-only", "empty", "none"],
)
def test_streamers_and_categories_without_a_setting_show_on(tmp_path, priority):
    # A config from before the settings keeps mining both, whatever the
    # list says.
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (_PRIORITY, priority),
        ('"categories": ["alpha", "beta"]', '"categories": []'),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["streamers"] is True
    assert result["sources"]["categories"] is True
    assert "always_on_sources" not in result


@pytest.mark.parametrize("value", [True, False])
def test_streamers_and_categories_follow_their_own_setting(tmp_path, value):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            '    "followers": False,\n',
            '    "followers": False,\n'
            f'    "streamers_enabled": {value},\n'
            f'    "categories_enabled": {value},\n',
        ),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["streamers"] is value
    assert result["sources"]["categories"] is value
    assert result["sources_editable"] is True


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
    "name, key",
    [("streamers", "streamers_enabled"), ("categories", "categories_enabled")],
)
@pytest.mark.parametrize("with_order", [False, True], ids=["toggle", "order"])
def test_save_turns_streamers_and_categories_off_with_their_own_setting(
    tmp_path, monkeypatch, name, key, with_order
):
    config = tmp_path / "config.py"
    _edited_config(config)
    shown = read_managed_web_config(config)
    payload = {"action": "update_sources", "values": {name: False}}
    if with_order:
        payload["order"] = shown["source_order"]

    result = update_managed_web_config(config, payload)

    assert result["sources"][name] is False
    executed = _executed_config(config)
    assert executed["MINE_CONFIG"][key] is False
    # The list and the source's own list stay as written.
    assert _PRIORITY in config.read_text(encoding="utf-8")
    assert executed["STREAMERS"]
    assert executed["MINE_CONFIG"]["categories"] == ["alpha", "beta"]
    category_lookups = []
    miner, loaded, _ = _started(monkeypatch, config, category_lookups)
    if name == "streamers":
        assert not {"one", "two"} & set(loaded)
    else:
        assert category_lookups == []
        assert miner.categories_enabled is False

    # And back on.
    update_managed_web_config(
        config, {"action": "update_sources", "values": {name: True}}
    )
    assert _executed_config(config)["MINE_CONFIG"][key] is True


def test_ordered_save_writes_every_source_where_dragged(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (_PRIORITY, _priority("BADGES", "FOLLOWERS")),
        ('"followers": False,', '"followers": True,'),
    )

    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": {
                "streamers": True,
                "followers": True,
                "categories": True,
                "badges": True,
                "wildcard_categories": False,
            },
            "order": _ORDER,
        },
    )

    executed = _executed_config(config)
    assert executed["MINER_CONFIG"]["streamer_source_priority"] == [
        StreamerSource.BADGES,
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]
    mine = executed["MINE_CONFIG"]
    assert mine["auto_mine_badge_drops"] is True
    # Unchanged, so not written.
    for key in (
        "streamers_enabled",
        "categories_enabled",
        "wildcard_categories",
        "followers_watch_streak",
    ):
        assert key not in mine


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
def test_toggle_keeps_the_order_as_written(tmp_path, priority, values):
    # The list sets only the order, so a toggle leaves it as written.
    flags = (
        ('"followers": False,', '"followers": True,'),
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": True,\n    "wildcard_categories": True,',
        ),
    )
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, priority), *flags)
    before = _running_order(config)

    update_managed_web_config(config, {"action": "update_sources", "values": values})

    assert f'"streamer_source_priority": {priority},' in config.read_text(
        encoding="utf-8"
    )
    turned_off = {
        StreamerSource.WILDCARD_CATEGORIES
        for name, enabled in values.items()
        if name == "wildcard_categories" and not enabled
    }
    assert _running_order(config) == [
        source for source in before if source not in turned_off
    ]


@pytest.mark.parametrize("name", ["streamers", "categories"])
def test_legacy_web_config_turning_an_always_on_source_off_keeps_it(
    tmp_path, caplog, name
):
    # Taken out of the list as before, so the miner still mines it after the
    # listed sources, and the warning says so.
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, _priority("CATEGORIES", "STREAMERS")))
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {name: False}}), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING):
        migrate_web_config(config)

    executed = _executed_config(config)
    priority = executed["MINER_CONFIG"]["streamer_source_priority"]
    kept = "STREAMERS" if name == "categories" else "CATEGORIES"
    assert priority == [getattr(StreamerSource, kept)]
    # Its own setting isn't written: the miner mined it then, and still does.
    assert "streamers_enabled" not in executed["MINE_CONFIG"]
    assert "categories_enabled" not in executed["MINE_CONFIG"]
    assert read_managed_web_config(config)["sources"][name] is True
    assert any(
        record.levelno == logging.WARNING
        and f"the {name} stream source" in record.message
        and "still mines it" in record.message
        for record in caplog.records
    )


def test_ordered_save_needs_no_values(tmp_path):
    # The payload can leave every source out of its values.
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, _priority("BADGES", "FOLLOWERS")))

    update_managed_web_config(
        config, {"action": "update_sources", "values": {}, "order": _ORDER}
    )

    executed = _executed_config(config)
    assert executed["MINER_CONFIG"]["streamer_source_priority"] == [
        getattr(StreamerSource, SOURCE_ENUM_BY_NAME[name]) for name in _ORDER
    ]
    assert "streamers_enabled" not in executed["MINE_CONFIG"]


@pytest.mark.parametrize(
    "replacement",
    [
        (
            '    "followers": False,\n',
            '    "followers": False,\n    **{"wildcard_categories": True},\n',
        ),
        (
            '    "followers": False,\n',
            '    "followers": False,\n    str("auto_mine_badge_drops"): True,\n',
        ),
        (
            '"category_drops_enabled": True,',
            '"category_drops_enabled": True,\n'
            '    **{"category_drops_override_streamers": True},',
        ),
    ],
    ids=["unpacked-flag", "computed-key", "unpacked-override"],
)
def test_switches_are_read_only_when_mine_config_hides_a_setting(tmp_path, replacement):
    config = tmp_path / "config.py"
    _edited_config(config, replacement)

    assert read_managed_web_config(config)["sources_editable"] is False


@pytest.mark.parametrize("value", ["1", "bool(False)", "None"])
@pytest.mark.parametrize("key", ["followers", "auto_mine_badge_drops"])
def test_a_flag_that_is_not_true_or_false_is_read_only(tmp_path, key, value):
    config = tmp_path / "config.py"
    _edited_config(config, (f'"{key}": False,', f'"{key}": {value},'))

    result = read_managed_web_config(config)

    assert result["sources_editable"] is False
    name = "badges" if key == "auto_mine_badge_drops" else key
    assert result["sources"][name] is False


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


@pytest.mark.parametrize("value", ["1", "bool(True)"])
@pytest.mark.parametrize(
    "key, payload",
    [
        ("followers", {"values": {"followers": False}}),
        ("auto_mine_badge_drops", {"values": {"badges": False}}),
        ("category_drops_override_streamers", {"values": {}}),
    ],
)
def test_save_refuses_to_replace_a_setting_it_cannot_show(
    tmp_path, key, payload, value
):
    config = tmp_path / "config.py"
    before = _edited_config(
        config,
        (
            '"followers": False,',
            '"followers": False,\n    "category_drops_override_streamers": False,',
        ),
        (f'"{key}": False,', f'"{key}": {value},'),
    )
    payload = {
        "action": "update_sources",
        "category_drops_override_streamers": True,
        **payload,
    }

    with pytest.raises(ConfigEditError, match="isn't True or False"):
        update_managed_web_config(config, payload)

    assert config.read_bytes() == before


@pytest.mark.parametrize("catalog", ["False", "bool(True)"])
def test_badges_are_locked_off_without_the_badge_catalog(tmp_path, catalog):
    # Only the catalog's worker finds badge campaigns.
    config = tmp_path / "config.py"
    before = _edited_config(
        config,
        (
            '"auto_mine_badge_drops": False,',
            f'"auto_mine_badge_drops": True,\n    "drop_badge_catalog": {catalog},',
        ),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["badges"] is False
    assert result["locked_sources"] == ["badges"]
    with pytest.raises(ConfigEditError, match="drop_badge_catalog"):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {"badges": True}}
        )
    assert config.read_bytes() == before
    # A save that leaves Badges alone, as the dashboard's does, keeps it.
    update_managed_web_config(
        config,
        {"action": "update_sources", "values": {"followers": True}, "order": _ORDER},
    )
    assert _executed_config(config)["MINE_CONFIG"]["auto_mine_badge_drops"] is True


@pytest.mark.parametrize("catalog", [None, "True"])
def test_badges_show_their_setting_with_the_badge_catalog(tmp_path, catalog):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": True,'
            + (f'\n    "drop_badge_catalog": {catalog},' if catalog else ""),
        ),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["badges"] is True
    assert result["locked_sources"] == []


def test_a_computed_key_elsewhere_in_mine_config_hides_no_setting(tmp_path):
    # str("category_limit") makes the whole dict unreadable as a value, but
    # every source setting is a literal entry after it.
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            '    "followers": False,\n',
            '    str("category_limit"): 5,\n'
            '    "streamers_enabled": True,\n'
            '    "followers": True,\n'
            '    "followers_watch_streak": True,\n'
            '    "categories_enabled": True,\n'
            '    "wildcard_categories": True,\n'
            '    "category_drops_override_streamers": True,\n'
            '    "wildcard_quests": True,\n'
            '    "drop_badge_catalog": True,\n',
        ),
        ('"auto_mine_badge_drops": False,', '"auto_mine_badge_drops": True,'),
    )

    result = read_managed_web_config(config)

    assert result["sources_editable"] is True
    assert result["sources"]["followers"] is True
    assert result["sources"]["badges"] is True
    assert result["sources"]["wildcard_categories"] is True
    assert result["category_drops_override_streamers"] is True
    assert result["wildcard_quests"] is True
    # Saving what the dashboard shows keeps every setting on.
    before = config.read_bytes()
    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": dict(result["sources"]),
            "order": result["source_order"],
            "category_drops_override_streamers": result[
                "category_drops_override_streamers"
            ],
            "wildcard_quests": result["wildcard_quests"],
        },
    )
    assert config.read_bytes() == before
    executed = _executed_config(config)["MINE_CONFIG"]
    for key in (
        "streamers_enabled",
        "followers",
        "categories_enabled",
        "auto_mine_badge_drops",
        "wildcard_categories",
        "category_drops_override_streamers",
        "wildcard_quests",
    ):
        assert executed[key] is True


def test_a_computed_key_could_set_a_missing_source_setting(tmp_path):
    # streamers_enabled isn't a literal entry, so str(...) could set it.
    config = tmp_path / "config.py"
    _edited_config(
        config,
        ('    "followers": False,\n', '    str("streamers_enabled"): False,\n'),
    )

    assert read_managed_web_config(config)["sources_editable"] is False
    with pytest.raises(ConfigEditError):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {"streamers": True}}
        )


def test_wildcard_is_locked_off_without_drops_only_channels(tmp_path):
    # The wildcard pass returns nothing with category_drops_enabled False.
    config = tmp_path / "config.py"
    before = _edited_config(
        config,
        (
            '"category_drops_enabled": True,',
            '"category_drops_enabled": False,\n    "wildcard_categories": True,',
        ),
    )

    result = read_managed_web_config(config)

    assert result["sources"]["wildcard_categories"] is False
    assert result["locked_sources"] == ["wildcard_categories"]
    with pytest.raises(ConfigEditError, match="category_drops_enabled"):
        update_managed_web_config(
            config,
            {"action": "update_sources", "values": {"wildcard_categories": True}},
        )
    assert config.read_bytes() == before


@pytest.mark.parametrize(
    "source, key, prerequisite",
    [
        ("badges", "auto_mine_badge_drops", '**{"drop_badge_catalog": False}'),
        ("badges", "auto_mine_badge_drops", 'str("drop_badge_catalog"): False'),
        ("badges", "auto_mine_badge_drops", '"drop_badge_catalog": bool(0)'),
        (
            "wildcard_categories",
            "wildcard_categories",
            '**{"category_drops_enabled": False}',
        ),
    ],
)
def test_a_save_wont_turn_on_a_source_whose_prerequisite_it_cant_read(
    tmp_path, source, key, prerequisite
):
    # The dashboard shows the switches read-only; a direct POST /config gets
    # the same refusal instead of a setting the miner wouldn't act on.
    # After every literal entry, so it is the one the miner uses.
    last = '"auto_mine_badge_drops": False,'
    config = tmp_path / "config.py"
    before = _edited_config(config, (last, f"{last}\n    {prerequisite},"))
    assert read_managed_web_config(config)["sources_editable"] is False

    with pytest.raises(ConfigEditError, match="config.py"):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {source: True}}
        )

    assert config.read_bytes() == before
    assert _executed_config(config)["MINE_CONFIG"].get(key) is not True


@pytest.mark.parametrize(
    "later",
    [
        'MINE_CONFIG["followers"] = False',
        'MINE_CONFIG.update({"wildcard_categories": True})',
        'MINER_CONFIG["streamer_source_priority"].append(StreamerSource.BADGES)',
        "ALIAS = MINE_CONFIG\nALIAS['followers'] = False",
        "def turn_off():\n    MINE_CONFIG['followers'] = False\n\n\nturn_off()",
        "from json import loads as MINE_CONFIG",
        "import json as MINER_CONFIG",
        "from os.path import *",
        "def MINE_CONFIG():\n    pass",
        "class MINER_CONFIG:\n    pass",
        "try:\n    pass\nexcept Exception as MINE_CONFIG:\n    pass",
        "match 1:\n    case MINE_CONFIG:\n        pass",
        "globals()['MINE_CONFIG'] = {}",
        "exec('MINE_CONFIG = {}')",
        "import sys\nsys.modules[__name__].__dict__['MINE_CONFIG'] = {}",
    ],
    ids=[
        "item",
        "update",
        "priority-append",
        "alias",
        "function",
        "import",
        "import-module",
        "wildcard-import",
        "def",
        "class",
        "except",
        "match",
        "globals",
        "exec",
        "module-dict",
    ],
)
def test_switches_are_read_only_when_config_changes_a_dict_later(tmp_path, later):
    config = tmp_path / "config.py"
    _edited_config(config, ('"followers": False,', '"followers": True,'))
    before = config.read_bytes() + (later + "\n").encode("utf-8")
    config.write_bytes(before)

    assert read_managed_web_config(config)["sources_editable"] is False
    with pytest.raises(ConfigEditError, match="after setting it"):
        update_managed_web_config(
            config,
            {
                "action": "update_sources",
                "values": {"followers": True},
                "order": _ORDER,
            },
        )
    assert config.read_bytes() == before


def test_switches_are_read_only_for_a_chained_assignment(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(config, ("MINE_CONFIG = {", "ALIAS = MINE_CONFIG = {"))

    assert read_managed_web_config(config)["sources_editable"] is False


def test_saving_keeps_left_out_followers_without_watch_streaks(tmp_path):
    # The miner mines them but gives them no watch streaks; an unchanged
    # save must keep it that way.
    config = tmp_path / "config.py"
    _edited_config(config, ('"followers": False,', '"followers": True,'))
    result = read_managed_web_config(config)
    assert result["sources"]["followers"] is True
    assert result["followers_without_watch_streaks"] is True

    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": {
                name: result["sources"][name]
                for name in ("followers", "badges", "wildcard_categories")
            },
            "order": result["source_order"],
            "category_drops_override_streamers": True,
        },
    )

    executed = _executed_config(config)
    priority = executed["MINER_CONFIG"]["streamer_source_priority"]
    assert StreamerSource.FOLLOWERS not in priority
    assert executed["MINE_CONFIG"]["followers"] is True
    assert executed["MINE_CONFIG"]["category_drops_override_streamers"] is True


@pytest.mark.parametrize(
    "priority", [_priority("STREAMERS", "FOLLOWERS", "CATEGORIES"), "[]", "None"]
)
def test_listed_followers_have_watch_streaks(tmp_path, priority):
    config = tmp_path / "config.py"
    _edited_config(
        config, (_PRIORITY, priority), ('"followers": False,', '"followers": True,')
    )

    assert read_managed_web_config(config)["followers_without_watch_streaks"] is False


def _followers_left_out_config(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (_PRIORITY, _priority("BADGES")),
        ('"followers": False,', '"followers": True,'),
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": True,\n    "wildcard_categories": True,',
        ),
    )
    return config


def _save_shown(config, order=None, values=None):
    result = read_managed_web_config(config)
    shown = {
        name: result["sources"][name]
        for name in ("followers", "badges", "wildcard_categories")
    }
    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": shown if values is None else values,
            "order": order or result["source_order"],
        },
    )


@pytest.mark.parametrize("send_followers", [True, False])
def test_unchanged_save_keeps_the_order_with_followers_left_out(
    tmp_path, send_followers
):
    config = _followers_left_out_config(tmp_path)
    before = _running_order(config)
    values = None if send_followers else {"badges": True, "wildcard_categories": True}

    _save_shown(config, values=values)

    assert _running_order(config) == before
    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert StreamerSource.FOLLOWERS not in priority


def _followers_get_streaks(config):
    """Whether the miner gives followed channels not in STREAMERS streaks."""
    executed = _executed_config(config)
    miner = object.__new__(TwitchChannelPointsMiner)
    priority = executed["MINER_CONFIG"].get("streamer_source_priority")
    miner.configured_source_priority = (
        list(priority) if isinstance(priority, (list, tuple)) else None
    )
    setting = executed["MINE_CONFIG"].get("followers_watch_streak")
    miner.followers_watch_streak = None if setting is None else setting is True
    return miner._followers_source_enabled()


@pytest.mark.parametrize(
    "order",
    [
        ["followers", "badges", "streamers", "categories", "wildcard_categories"],
        ["badges", "streamers", "followers", "wildcard_categories", "categories"],
    ],
    ids=["followers-first", "after-followers-reordered"],
)
def test_reorder_with_followers_left_out_keeps_their_watch_streaks_off(tmp_path, order):
    # Any order can be saved now: the list names every source, and
    # followers_watch_streak keeps the streaks off as the list did.
    config = _followers_left_out_config(tmp_path)
    assert _followers_get_streaks(config) is False

    _save_shown(config, order=order)

    assert _running_order(config) == [
        getattr(StreamerSource, SOURCE_ENUM_BY_NAME[name]) for name in order
    ]
    executed = _executed_config(config)
    assert StreamerSource.FOLLOWERS in (
        executed["MINER_CONFIG"]["streamer_source_priority"]
    )
    assert executed["MINE_CONFIG"]["followers_watch_streak"] is False
    assert _followers_get_streaks(config) is False
    assert read_managed_web_config(config)["followers_without_watch_streaks"] is True


@pytest.mark.parametrize("reorder", [False, True])
def test_turning_followers_on_brings_their_watch_streaks(tmp_path, reorder):
    # Followers is off and the list leaves it out (klept0's #482 review).
    # Turning it on in the dashboard used to add it to the list, which gave
    # followed channels their streaks; it still does, with or without a new
    # order.
    config = tmp_path / "config.py"
    _edited_config(config)
    result = read_managed_web_config(config)
    assert result["sources"]["followers"] is False
    assert result["followers_without_watch_streaks"] is False
    order = list(result["source_order"])
    if reorder:
        order.remove("followers")
        order.insert(0, "followers")

    _save_shown(
        config,
        order=order,
        values={"followers": True, "badges": False, "wildcard_categories": False},
    )

    executed = _executed_config(config)
    assert executed["MINE_CONFIG"]["followers"] is True
    # Also with a new order that names Followers: a running miner keeps the
    # list it started with until a restart, but applies the setting.
    assert executed["MINE_CONFIG"]["followers_watch_streak"] is True
    assert _followers_get_streaks(config) is True
    assert read_managed_web_config(config)["followers_without_watch_streaks"] is False


@pytest.mark.parametrize("reorder", [False, True])
def test_followers_turned_on_in_the_dashboard_get_streaks_on_reload(tmp_path, reorder):
    # The running miner keeps the priority list it started with (no
    # FOLLOWERS) and applies the saved MINE_CONFIG on reload.
    config = tmp_path / "config.py"
    _edited_config(config)
    startup = _executed_config(config)
    twitch = FakeTwitch(eligible_categories=[], wildcard_categories=[])
    twitch.get_followers = lambda order=None, none_on_error=False: ["followed"]
    miner = _bare_miner(twitch)
    miner.running = True
    miner.watch_streak_cache = None
    miner.followers_enabled = False
    miner.followers_watch_streak = None
    miner.followed_usernames = frozenset()
    miner.configured_source_priority = list(
        startup["MINER_CONFIG"]["streamer_source_priority"]
    )
    order = list(read_managed_web_config(config)["source_order"])
    if reorder:
        order.remove("followers")
        order.insert(0, "followers")

    _save_shown(
        config,
        order=order,
        values={"followers": True, "badges": False, "wildcard_categories": False},
    )
    miner.refresh_followers(_executed_config(config)["MINE_CONFIG"])

    (followed,) = miner.streamers
    assert followed.from_followers is True
    assert followed.settings.watch_streak is True


@pytest.mark.parametrize(
    "order, written, shown_order",
    [
        # Followers keeps its place: the miner runs it right after the
        # sources the list names.
        (
            ["badges", "streamers", "followers", "categories", "wildcard_categories"],
            ["BADGES"],
            ["badges", "streamers", "followers", "categories", "wildcard_categories"],
        ),
        (
            ["streamers", "badges", "followers", "categories", "wildcard_categories"],
            ["STREAMERS", "BADGES"],
            ["streamers", "badges", "followers", "categories", "wildcard_categories"],
        ),
        # It can't run first without being listed, so the others are all
        # written and it runs last until it is turned on.
        (
            ["followers", "badges", "streamers", "categories", "wildcard_categories"],
            ["BADGES", "STREAMERS", "CATEGORIES", "WILDCARD_CATEGORIES"],
            ["badges", "streamers", "categories", "wildcard_categories", "followers"],
        ),
    ],
    ids=["keeps-place", "keeps-place-two-listed", "runs-last"],
)
@pytest.mark.parametrize("then", ["hand-edit", "dashboard"])
def test_a_reorder_with_followers_off_keeps_the_list_deciding_their_streaks(
    tmp_path, order, written, shown_order, then
):
    # Followers is off, followers_watch_streak is missing, and the list
    # leaves Followers out. A list naming it would turn the streaks on after
    # a hand edit turns Followers on, so the reorder keeps it out and writes
    # no setting (klept0's #482 reviews).
    config = tmp_path / "config.py"
    _edited_config(config)
    shown = {"followers": False, "badges": False, "wildcard_categories": False}

    _save_shown(config, order=order, values=shown)

    executed = _executed_config(config)
    assert executed["MINER_CONFIG"]["streamer_source_priority"] == [
        getattr(StreamerSource, member) for member in written
    ]
    assert "followers_watch_streak" not in executed["MINE_CONFIG"]
    assert read_managed_web_config(config)["source_order"] == shown_order

    if then == "hand-edit":
        # As before the setting: Followers on by hand keeps them off.
        _hand_edit_followers_on(config)
        assert _followers_get_streaks(config) is False
        assert read_managed_web_config(config)["followers_without_watch_streaks"]
    else:
        # As adding it to the list did: the dashboard turns them on.
        _save_shown(config, values={**shown, "followers": True})
        executed = _executed_config(config)
        assert executed["MINE_CONFIG"]["followers"] is True
        assert executed["MINE_CONFIG"]["followers_watch_streak"] is True
        assert _followers_get_streaks(config) is True


def test_a_reorder_that_only_moves_followers_while_off_leaves_the_list(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            _PRIORITY,
            _priority("STREAMERS", "CATEGORIES", "BADGES", "WILDCARD_CATEGORIES"),
        ),
    )
    before = config.read_text(encoding="utf-8")
    shown = {"followers": False, "badges": False, "wildcard_categories": False}

    # Followers runs last; it can't run first without being listed, so the
    # list already gives the order the save can write and stays as it is.
    _save_shown(
        config,
        order=["followers", "streamers", "categories", "badges", "wildcard_categories"],
        values=shown,
    )

    assert config.read_text(encoding="utf-8") == before


def test_turning_followers_off_with_a_reorder_keeps_it_out_of_the_list(tmp_path):
    # The list kept followed channels' streaks off while Followers ran; it
    # still does once Followers is turned on again by hand.
    config = _followers_left_out_config(tmp_path)
    assert _followers_get_streaks(config) is False

    _save_shown(
        config,
        order=["badges", "followers", "streamers", "categories", "wildcard_categories"],
        values={"followers": False, "badges": True, "wildcard_categories": True},
    )

    executed = _executed_config(config)
    assert executed["MINE_CONFIG"]["followers"] is False
    assert "followers_watch_streak" not in executed["MINE_CONFIG"]
    assert StreamerSource.FOLLOWERS not in (
        executed["MINER_CONFIG"]["streamer_source_priority"]
    )
    _hand_edit_followers_on(config)
    assert _followers_get_streaks(config) is False


def test_turning_followers_on_keeps_a_written_watch_streak_setting(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            '"followers": False,',
            '"followers": False,\n    "followers_watch_streak": False,',
        ),
    )

    _save_shown(
        config,
        values={"followers": True, "badges": False, "wildcard_categories": False},
    )

    executed = _executed_config(config)
    assert executed["MINE_CONFIG"]["followers"] is True
    assert executed["MINE_CONFIG"]["followers_watch_streak"] is False
    assert read_managed_web_config(config)["followers_without_watch_streaks"] is True


@pytest.mark.parametrize(
    "priority, setting, streaks",
    [
        (_priority("BADGES"), None, False),
        (_priority("BADGES"), "True", True),
        (_priority("BADGES"), "False", False),
        ("[]", None, True),
        ("[]", "False", False),
        (_priority("FOLLOWERS"), "False", False),
        (_priority("FOLLOWERS"), None, True),
    ],
)
def test_followers_watch_streak_setting_decides_over_the_list(
    tmp_path, priority, setting, streaks
):
    config = tmp_path / "config.py"
    followers = '"followers": True,'
    if setting is not None:
        followers += f'\n    "followers_watch_streak": {setting},'
    _edited_config(config, (_PRIORITY, priority), ('"followers": False,', followers))

    assert _followers_get_streaks(config) is streaks
    result = read_managed_web_config(config)
    assert result["followers_without_watch_streaks"] is (not streaks)
    assert result["sources_editable"] is True


def test_an_unreadable_followers_watch_streak_is_read_only(tmp_path):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        ('"followers": False,', '"followers": True,\n    "followers_watch_streak": 1,'),
    )

    assert read_managed_web_config(config)["sources_editable"] is False


def test_a_none_followers_watch_streak_leaves_it_to_the_list(tmp_path):
    # None works like a missing setting in the miner, so a reorder that names
    # Followers writes False to keep the streaks the list turned off.
    config = _followers_left_out_config(tmp_path)
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace(
            '"followers": True,',
            '"followers": True,\n    "followers_watch_streak": None,',
            1,
        ),
        encoding="utf-8",
    )
    assert _followers_get_streaks(config) is False
    result = read_managed_web_config(config)
    assert result["sources_editable"] is True
    assert result["followers_without_watch_streaks"] is True

    _save_shown(
        config,
        order=["followers", "badges", "streamers", "categories", "wildcard_categories"],
    )

    executed = _executed_config(config)
    assert executed["MINE_CONFIG"]["followers_watch_streak"] is False
    assert _followers_get_streaks(config) is False
    assert config.read_text(encoding="utf-8").count("followers_watch_streak") == 1


def test_save_moves_sources_before_left_out_followers(tmp_path):
    config = _followers_left_out_config(tmp_path)

    _save_shown(
        config,
        order=["streamers", "badges", "followers", "categories", "wildcard_categories"],
    )

    assert _running_order(config) == [
        StreamerSource.STREAMERS,
        StreamerSource.BADGES,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


def test_a_wildcard_import_before_the_dicts_is_fine(tmp_path):
    # The assignments below it replace anything it binds.
    config = tmp_path / "config.py"
    _edited_config(
        config, ("import logging\n", "import logging\nfrom os.path import *\n")
    )

    assert read_managed_web_config(config)["sources_editable"] is True


@pytest.mark.parametrize("enabled", [True, False, None])
def test_reload_applies_the_categories_switch(enabled):
    # A reload turns the Categories source off or on like emptying or
    # filling MINE_CONFIG["categories"]; a missing setting means on.
    twitch = FakeTwitch(eligible_categories=[], wildcard_categories=[])
    looked_up = []
    lookup = twitch.filter_categories_with_active_drops

    def filter_categories(categories, **kwargs):
        looked_up.append(list(categories))
        return lookup(categories, **kwargs)

    twitch.filter_categories_with_active_drops = filter_categories
    miner = _bare_miner(twitch)
    mine_config = {"categories": ["rust"]}
    if enabled is not None:
        mine_config["categories_enabled"] = enabled

    miner.refresh_categories(mine_config)

    on = enabled is not False
    assert miner.categories_enabled is on
    assert looked_up == [["rust"] if on else []]
    assert twitch.configured_category_slugs == ({"rust"} if on else set())
    # The list itself is kept for when the source is turned back on.
    assert mine_config["categories"] == ["rust"]


class _LockAfterReload:
    """config_reload_lock that runs one config reload on its own thread, to
    the end, just before the next acquire: the reload wins the race for the
    lock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.reload = None

    def __enter__(self):
        reload, self.reload = self.reload, None
        if reload is not None:
            thread = threading.Thread(target=reload, daemon=True)
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
        return self.lock.__enter__()

    def __exit__(self, *exc_info):
        return self.lock.__exit__(*exc_info)


@pytest.mark.parametrize("reload_turns_categories_off", [True, False])
def test_scheduled_refresh_after_a_reload_keeps_the_categories_switch(
    reload_turns_categories_off,
):
    # The main loop decides a refresh is due, then waits for the lock while a
    # reload turns Categories off and retires their channels. The refresh
    # must not add them back with the categories it read before.
    twitch = FakeTwitch(eligible_categories=["rust"], wildcard_categories=[])
    lookup = twitch.filter_categories_with_active_drops
    # Only the categories asked about can have an active campaign.
    twitch.filter_categories_with_active_drops = lambda categories, **kwargs: [
        category for category in lookup(categories, **kwargs) if category in categories
    ]
    miner = _bare_miner(twitch)
    lock = miner.config_reload_lock = _LockAfterReload()
    configured = ["rust"]
    miner.refresh_categories({"categories": configured})
    assert [streamer.username for streamer in miner.streamers] == ["rust-streamer"]

    reloaded = []
    if reload_turns_categories_off:

        def reload():
            miner.refresh_categories(
                {"categories": configured, "categories_enabled": False}
            )
            reloaded.append([streamer.username for streamer in miner.streamers])

        lock.reload = reload
    lookups = len(twitch.filter_calls)

    miner._TwitchChannelPointsMiner__refresh_scheduled_categories(
        configured,
        blacklist=[],
        drops_enabled=True,
        limit=30,
        sort_by="VIEWERS_DESC",
        campaign_order="ORDER",
        category_chat=ChatPresence.NEVER,
        category_log_level=logging.INFO,
    )

    if reload_turns_categories_off:
        assert reloaded == [[]]
        assert miner.streamers == []
        # The reload's lookup only: the scheduled refresh made none.
        assert len(twitch.filter_calls) == lookups + 1
    else:
        assert [streamer.username for streamer in miner.streamers] == ["rust-streamer"]
        assert len(twitch.filter_calls) == lookups + 1


def _watch_reloads(monkeypatch, initial, *updates, followers_results=()):
    """Run the config watcher over updates; return what it asked the miner.

    followers_results: what refresh_followers returns, call by call (None
    once they run out).
    """
    calls = []
    followers_results = list(followers_results)

    def refresh_followers(config):
        calls.append(
            (
                "followers",
                config.get("followers"),
                config.get("followers_watch_streak"),
            )
        )
        return followers_results.pop(0) if followers_results else None

    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=lambda items: calls.append(
            ("add", sorted(runner._streamer_username(item) for item in items))
        ),
        remove_streamers=lambda names: calls.append(("remove", sorted(names))),
        refresh_categories=lambda config: calls.append(
            ("refresh", config.get("categories_enabled"))
        ),
        refresh_followers=refresh_followers,
        refresh_badge_drops=lambda config, check=False: calls.append(
            ("badges", config.get("auto_mine_badge_drops"), check)
        ),
    )
    digests = iter([b"initial", *(bytes([index]) for index in range(len(updates)))])
    loads = iter(updates)
    remaining = [len(updates)]

    def load(_path):
        remaining[0] -= 1
        if not remaining[0]:
            miner.running = False
        return next(loads)

    monkeypatch.setattr(runner, "_config_digest", lambda _path: next(digests))
    monkeypatch.setattr(runner.time, "sleep", lambda _interval: None)
    monkeypatch.setattr(runner, "_load_config", load)
    runner._watch_config("config.py", miner, initial, 1)
    return calls


def _loaded(mine, streamers=("one", "two")):
    return SimpleNamespace(
        STREAMERS=list(streamers),
        MINER_CONFIG={},
        ANALYTICS_CONFIG=None,
        MINE_CONFIG=dict(mine),
    )


def test_a_followers_reload_that_could_not_load_them_is_retried(monkeypatch):
    # refresh_followers returns False when the follow list failed to load
    # and Followers stays off: the next reload must ask again, even with the
    # same switch, or it never would.
    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": []}),
        _loaded({"categories": [], "followers": True}),
        _loaded({"categories": [], "followers": True}),
        _loaded({"categories": [], "followers": True}),
        followers_results=[False, True],
    )

    assert calls == [("followers", True, None), ("followers", True, None)]


def test_reload_turns_the_streamers_source_off_and_on(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": []}),
            _loaded({"categories": [], "streamers_enabled": False}),
            _loaded({"categories": [], "streamers_enabled": True}),
        )

    assert calls == [("remove", ["one", "two"]), ("add", ["one", "two"])]
    # Applied live, so no restart is asked for.
    assert "require a restart" not in caplog.text


@pytest.mark.parametrize(
    "mine",
    [
        {"categories": ["rust"]},
        {"categories": [], "wildcard_categories": True},
        {"categories": [], "wildcard_quests": True},
    ],
)
def test_turning_streamers_off_looks_for_them_in_the_mined_categories(
    monkeypatch, mine
):
    # Startup builds a channel in STREAMERS without from_category even when a
    # mined category also finds it, so the removal must be followed by a
    # category refresh, as a restart with the same settings would load it.
    calls = _watch_reloads(
        monkeypatch,
        _loaded(mine),
        _loaded({**mine, "streamers_enabled": False}),
    )

    assert calls == [("remove", ["one", "two"]), ("refresh", True)]


def test_turning_wildcard_quests_on_and_off_is_applied_without_a_restart(
    monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": []}),
            _loaded({"categories": [], "wildcard_quests": True}),
            _loaded({"categories": [], "wildcard_quests": False}),
        )

    assert calls == [("refresh", True), ("refresh", True)]
    assert "require a restart" not in caplog.text


def test_turning_streamers_off_needs_no_refresh_without_mined_categories(
    monkeypatch,
):
    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": ["rust"], "categories_enabled": False}),
        _loaded(
            {
                "categories": ["rust"],
                "categories_enabled": False,
                "streamers_enabled": False,
            }
        ),
    )

    assert calls == [("remove", ["one", "two"])]


def test_reload_starts_streamers_that_were_off_at_startup(monkeypatch):
    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": [], "streamers_enabled": False}),
        _loaded({"categories": []}),
    )

    assert calls == [("add", ["one", "two"])]


class _RecordingThread:
    """Stands in for threading.Thread so no campaign sync worker runs."""

    created = []

    def __init__(self, target=None, args=(), name=None, **kwargs):
        self.target = target
        self.args = args
        self.name = name
        self.starts = 0
        _RecordingThread.created.append(self)

    def start(self):
        self.starts += 1


def _reloading_miner(monkeypatch, twitch=None):
    """A miner the config watcher drives, as runner.main gives it, with
    every source off at startup: no campaign sync worker was started."""
    miner = _bare_miner(twitch or FakeTwitch([], []))
    miner.running = True
    miner.sync_campaigns_thread = None
    miner.workers_stopping = threading.Event()
    miner.config_reload_lock = threading.RLock()
    miner.watch_streak_cache = None
    miner.followers_enabled = False
    miner.followers_watch_streak = None
    miner.configured_source_priority = None
    miner.followed_usernames = frozenset()
    _RecordingThread.created = []
    monkeypatch.setattr(miner_module.threading, "Thread", _RecordingThread)
    return miner


def _watch_real_reloads(monkeypatch, miner, initial, *updates):
    """Run the config watcher over updates against a real miner.

    Unlike _watch_reloads, the miner keeps running while an update is
    applied (add_streamers does nothing once it stops): the watcher is
    stopped at its next check, once the updates have run out.
    """
    digests = iter([b"initial", *(bytes([index]) for index in range(len(updates)))])
    last = [b"initial"]

    def digest(_path):
        try:
            last[0] = next(digests)
        except StopIteration:
            miner.running = False
        return last[0]

    loads = iter(updates)
    monkeypatch.setattr(runner, "_config_digest", digest)
    monkeypatch.setattr(runner.time, "sleep", lambda _interval: None)
    monkeypatch.setattr(runner, "_load_config", lambda _path: next(loads))
    runner._watch_config("config.py", miner, initial, 1)


def _sync_workers():
    return [
        thread
        for thread in _RecordingThread.created
        if thread.name == "Sync campaigns/inventory"
    ]


def test_turning_streamers_on_starts_the_campaign_sync_worker_once(monkeypatch):
    # #489: with every source off at startup no channel claimed Drops, so
    # no worker was started; the channels Explicit streamers adds at
    # runtime need it, as they would have had it at startup.
    miner = _reloading_miner(monkeypatch)

    _watch_real_reloads(
        monkeypatch,
        miner,
        _loaded({"categories": [], "streamers_enabled": False}),
        _loaded({"categories": []}),
        _loaded({"categories": []}, streamers=("one", "two", "three")),
    )

    assert [streamer.username for streamer in miner.streamers] == [
        "one",
        "two",
        "three",
    ]
    # One worker for the two channels of the first reload, and none more
    # for the channel the second adds.
    workers = _sync_workers()
    assert len(workers) == 1
    assert workers[0].target == miner.twitch.sync_campaigns
    assert workers[0].args == (miner.streamers,)
    assert workers[0].starts == 1
    assert miner.sync_campaigns_thread is workers[0]


def test_turning_streamers_on_without_drops_starts_no_campaign_sync_worker(
    monkeypatch,
):
    miner = _reloading_miner(monkeypatch)
    # _bare_miner has just replaced the defaults.
    monkeypatch.setattr(Settings.streamer_settings, "claim_drops", False)

    _watch_real_reloads(
        monkeypatch,
        miner,
        _loaded({"categories": [], "streamers_enabled": False}),
        _loaded({"categories": []}),
    )

    assert [streamer.username for streamer in miner.streamers] == ["one", "two"]
    assert _sync_workers() == []
    assert miner.sync_campaigns_thread is None


def test_turning_streamers_on_during_shutdown_starts_no_campaign_sync_worker(
    monkeypatch,
):
    miner = _reloading_miner(monkeypatch)
    miner.workers_stopping.set()

    _watch_real_reloads(
        monkeypatch,
        miner,
        _loaded({"categories": [], "streamers_enabled": False}),
        _loaded({"categories": []}),
    )

    assert miner.streamers == []
    assert _sync_workers() == []
    assert miner.sync_campaigns_thread is None


def test_turning_followers_on_still_starts_the_campaign_sync_worker_once(
    monkeypatch,
):
    # The Followers path starts the worker through the same helper.
    twitch = FakeTwitch([], [])
    twitch.get_followers = lambda order=None, none_on_error=False: ["alpha", "beta"]
    miner = _reloading_miner(monkeypatch, twitch)

    miner.refresh_followers({"followers": True})

    assert [streamer.username for streamer in miner.streamers] == ["alpha", "beta"]
    workers = _sync_workers()
    assert len(workers) == 1
    assert workers[0].target == twitch.sync_campaigns
    assert workers[0].starts == 1
    assert miner.sync_campaigns_thread is workers[0]


def test_listing_an_already_tracked_channel_starts_no_campaign_sync_worker(
    monkeypatch,
):
    # Only channels the call appends count: one already tracked came from a
    # source that decided about the worker when it added the channel.
    miner = _reloading_miner(monkeypatch)
    found = Streamer(
        "one",
        settings=StreamerSettings(claim_drops=True, chat=ChatPresence.NEVER),
        from_category=True,
    )
    miner.streamers.append(found)
    miner.original_streamers.append(0)

    miner.add_streamers(["one"])

    assert miner.streamers == [found]
    assert found.explicitly_configured is True
    assert _sync_workers() == []
    assert miner.sync_campaigns_thread is None


def test_channels_added_before_an_error_still_start_the_campaign_sync_worker(
    monkeypatch,
):
    class FailingTwitch(FakeTwitch):
        def get_channel_id(self, username):
            if username == "two":
                raise RuntimeError("lookup failed")
            return super().get_channel_id(username)

    miner = _reloading_miner(monkeypatch, FailingTwitch([], []))

    with pytest.raises(RuntimeError, match="lookup failed"):
        miner.add_streamers(["one", "two", "three"])

    assert [streamer.username for streamer in miner.streamers] == ["one"]
    workers = _sync_workers()
    assert len(workers) == 1
    assert workers[0].starts == 1
    assert miner.sync_campaigns_thread is workers[0]


def test_reload_applies_the_categories_switch_without_a_restart(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": ["rust"]}),
            _loaded({"categories": ["rust"], "categories_enabled": False}),
        )

    assert calls == [("refresh", False)]
    assert "require a restart" not in caplog.text


def test_reload_applies_the_followers_watch_streak(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": []}),
            _loaded({"categories": [], "followers_watch_streak": False}),
        )

    assert calls == [("followers", False, False)]
    assert "require a restart" not in caplog.text


def test_reload_turns_followers_and_badges_on_and_off(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": []}),
            _loaded(
                {"categories": [], "followers": True, "auto_mine_badge_drops": True}
            ),
            _loaded({"categories": [], "followers": True}),
            _loaded({"categories": []}),
        )

    assert calls == [
        ("followers", True, None),
        # Turned on last, so its first check sees what the others loaded.
        ("badges", True, True),
        ("badges", False, False),
        ("followers", False, None),
    ]
    assert "require a restart" not in caplog.text


@pytest.mark.parametrize(
    "before, after, first",
    [
        (
            {"followers": True},
            {},
            ("followers", False, None),
        ),
        (
            {"categories_enabled": True},
            {"categories_enabled": False},
            ("refresh", False),
        ),
    ],
)
def test_a_source_turned_off_is_followed_by_a_badge_check(
    monkeypatch, before, after, first
):
    # Badge discovery skips a channel another source has loaded, so after
    # that source retires channels a check runs now, as startup would load
    # one of them for its badge campaign.
    mine = {"categories": ["rust"], "auto_mine_badge_drops": True}
    calls = _watch_reloads(
        monkeypatch,
        _loaded({**mine, **before}),
        _loaded({**mine, **after}),
    )

    assert calls[0] == first
    assert calls[-1] == ("badges", True, True)


def test_a_streamers_removal_is_followed_by_a_badge_check(monkeypatch):
    mine = {"categories": [], "auto_mine_badge_drops": True}
    calls = _watch_reloads(
        monkeypatch,
        _loaded(mine),
        _loaded(mine, streamers=("one",)),
    )

    assert calls == [("remove", ["two"]), ("badges", True, True)]


def test_no_badge_check_without_badges_or_changes(monkeypatch):
    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": [], "auto_mine_badge_drops": True}),
        _loaded({"categories": [], "auto_mine_badge_drops": True}, ("one", "two", "x")),
        _loaded({"categories": []}, ("one", "two", "x")),
        _loaded({"categories": []}, ("one",)),
    )

    assert calls == [
        ("add", ["x"]),
        ("badges", False, False),
        ("remove", ["two", "x"]),
    ]


@pytest.mark.parametrize(
    "turned_off", [{"followers": True}, {"auto_mine_badge_drops": True}]
)
def test_turning_followers_or_badges_off_looks_in_the_mined_categories(
    monkeypatch, turned_off
):
    # Startup would load a channel that only left with the source from a
    # mined category that also finds it.
    mine = {"categories": ["rust"]}
    calls = _watch_reloads(
        monkeypatch,
        _loaded({**mine, **turned_off}),
        _loaded(mine),
    )

    assert calls[-1] == ("refresh", True)
    assert len(calls) == 2


def test_reload_turns_followers_on_between_additions_and_removals(monkeypatch):
    # An added channel is loaded with its STREAMERS settings before
    # Followers could load it as a followed one, and a removed one that is
    # followed is still known to be followed when it is removed.
    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": []}, streamers=("one", "two")),
        _loaded({"categories": [], "followers": True}, streamers=("two", "three")),
    )

    assert calls == [
        ("add", ["three"]),
        ("followers", True, None),
        ("remove", ["one"]),
    ]


@pytest.mark.parametrize(
    "key, before, after, expected",
    [
        # The miner turns a switch on only when it is True: 1 is off.
        ("followers", 1, True, [("followers", True, None)]),
        ("followers", True, 1, [("followers", 1, None), ("refresh", True)]),
        (
            "followers_watch_streak",
            1,
            True,
            [("followers", False, True)],
        ),
        ("auto_mine_badge_drops", 1, True, [("badges", True, True)]),
        (
            "auto_mine_badge_drops",
            True,
            1,
            [("badges", 1, False), ("refresh", True)],
        ),
        ("categories_enabled", True, 1, [("refresh", 1)]),
        ("categories_enabled", 1, True, [("refresh", True)]),
    ],
)
def test_reload_tells_true_from_one(monkeypatch, key, before, after, expected):
    mine = {"categories": ["rust"]}
    calls = _watch_reloads(
        monkeypatch,
        _loaded({**mine, key: before}),
        _loaded({**mine, key: after}),
    )

    assert calls == expected


def test_followers_order_still_asks_for_a_restart(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.logger.name):
        calls = _watch_reloads(
            monkeypatch,
            _loaded({"categories": []}),
            _loaded({"categories": [], "followers_order": "DESC"}),
        )

    assert calls == []
    assert "require a restart" in caplog.text


def test_turning_streamers_off_keeps_a_channel_that_is_also_followed(
    tmp_path, monkeypatch
):
    # "followed" is in STREAMERS and followed: startup builds it as a
    # configured streamer, without from_followers. Turning the Explicit
    # streamers source off removes STREAMERS, but the channel is still
    # followed, so it stays, as a restart would load it.
    config = tmp_path / "config.py"
    _edited_config(
        config,
        (
            'STREAMERS = [Streamer("one", settings=StreamerSettings(favorite=True)), '
            '"two"]',
            'STREAMERS = ["Followed", "two"]',
        ),
        ('"followers": False,', '"followers": True,'),
    )
    started, loaded, _ = _started(monkeypatch, config)
    assert loaded == ["followed", "two"]

    followed = Streamer("followed", explicitly_configured=True)
    listed = Streamer("two", explicitly_configured=True)
    websocket_pool = SimpleNamespace(removed=[])
    websocket_pool.remove_streamer_topics = websocket_pool.removed.append
    miner = SimpleNamespace(
        running=True,
        ws_pool=websocket_pool,
        config_reload_lock=threading.RLock(),
        streamers=[followed, listed],
        original_streamers=[100, 200],
        followed_usernames=started.followed_usernames,
        _record_daily_report_retirements=lambda retained: None,
    )

    calls = _watch_reloads(
        monkeypatch,
        _loaded({"categories": []}, streamers=("Followed", "two")),
        _loaded(
            {"categories": [], "streamers_enabled": False},
            streamers=("Followed", "two"),
        ),
    )
    assert calls == [("remove", ["followed", "two"])]
    TwitchChannelPointsMiner.remove_streamers(miner, calls[0][1])

    assert miner.streamers == [followed]
    assert miner.original_streamers == [100]
    assert websocket_pool.removed == [listed]
    assert followed.explicitly_configured is False
    assert followed.from_followers is True


def _legacy_thirteen_config(tmp_path, sources, mine_extra="", followers="False"):
    """A version 13 config.py whose list leaves Followers out, with a
    web-config.json saved before the sources had their own settings."""
    config = tmp_path / "config.py"
    _edited_config(
        config,
        ("import logging\n", "CONFIG_VERSION = 13\nimport logging\n"),
        ('"followers": False,', f'"followers": {followers},' + mine_extra),
    )
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": sources}), encoding="utf-8"
    )
    return config


def _hand_edit_followers_on(config):
    """Set MINE_CONFIG["followers"] to True in config.py, as a user would."""
    text = config.read_text(encoding="utf-8")
    edited, count = re.subn(
        r"""(["']followers["']\s*:\s*)False""", r"\1True", text, count=1
    )
    assert count == 1
    config.write_text(edited, encoding="utf-8")


@pytest.mark.parametrize(
    "sources, followers, setting",
    [
        # Followers added to the list: their streaks came on with it.
        ({"followers": True}, "False", True),
        ({"followers": True, "badges": True}, "False", True),
        # The list still leaves Followers out while Followers runs.
        ({"badges": True}, "True", False),
        # Followers is off after the save and the list leaves it out:
        # neither value keeps what the list did, so the setting is left out
        # and the list still decides (klept0's #482 reviews).
        ({"badges": True}, "False", None),
        ({"followers": False}, "True", None),
    ],
)
def test_startup_migrations_keep_watch_streaks_of_a_legacy_sources_save(
    tmp_path, sources, followers, setting
):
    config = _legacy_thirteen_config(tmp_path, sources, followers=followers)

    loaded = runner._load_config(config)

    followers_on = sources.get("followers", followers == "True")
    assert loaded.MINE_CONFIG["followers"] is followers_on
    assert loaded.MINE_CONFIG.get("followers_watch_streak") is setting
    assert not (tmp_path / "web-config.json").exists()
    if setting is not None:
        assert _followers_get_streaks(config) is setting
        return
    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert priority and StreamerSource.FOLLOWERS not in priority
    # Turned on by hand, followed channels get no streaks, as before the
    # setting.
    _hand_edit_followers_on(config)
    assert _followers_get_streaks(config) is False


@pytest.mark.parametrize("then", ["hand-edit", "dashboard"])
def test_upgrade_with_followers_off_keeps_the_list_deciding_their_streaks(
    tmp_path, then
):
    # Version 13, Followers off, and a list that leaves Followers out
    # (klept0's #482 reviews): the upgrade writes no setting and keeps the
    # list as it is, so what turning Followers on does is unchanged.
    config = tmp_path / "config.py"
    _edited_config(
        config, ("import logging\n", "CONFIG_VERSION = 13\nimport logging\n")
    )

    loaded = runner._load_config(config)

    assert loaded.MINE_CONFIG["followers"] is False
    assert "followers_watch_streak" not in loaded.MINE_CONFIG
    assert "followers_watch_streak" not in config.read_text(encoding="utf-8")
    assert _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"] == [
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
    ]
    # Upgraded, so the next start doesn't migrate it again.
    assert _executed_config(config)["CONFIG_VERSION"] == CONFIG_VERSION
    if then == "hand-edit":
        _hand_edit_followers_on(config)
        assert _followers_get_streaks(config) is False
    else:
        _save_shown(
            config,
            values={"followers": True, "badges": False, "wildcard_categories": False},
        )
        executed = _executed_config(config)
        assert executed["MINE_CONFIG"]["followers"] is True
        assert executed["MINE_CONFIG"]["followers_watch_streak"] is True
        assert _followers_get_streaks(config) is True


def test_dashboard_turns_on_watch_streaks_after_a_legacy_save_left_them_out(
    tmp_path,
):
    # Turning Followers on in the dashboard used to add it to the list,
    # which gave its channels streaks; the setting does that now.
    config = _legacy_thirteen_config(tmp_path, {"followers": False}, followers="True")
    runner._load_config(config)
    assert "followers_watch_streak" not in _executed_config(config)["MINE_CONFIG"]

    _save_shown(
        config,
        values={"followers": True, "badges": False, "wildcard_categories": False},
    )

    executed = _executed_config(config)
    assert executed["MINE_CONFIG"]["followers"] is True
    assert executed["MINE_CONFIG"]["followers_watch_streak"] is True
    assert _followers_get_streaks(config) is True


@pytest.mark.parametrize(
    "value, defined, setting",
    [
        # Read through the name, as the miner gets it: Followers runs.
        ("FOLLOW", "FOLLOW = True\n", False),
        # Can't be read: writing True would turn on streaks the list kept
        # off, so the setting is left out and the list decides.
        ("bool(1)", "", None),
    ],
    ids=["named", "computed"],
)
def test_legacy_sources_save_reads_followers_as_the_miner_gets_it(
    tmp_path, value, defined, setting
):
    config = tmp_path / "config.py"
    _edited_config(
        config,
        ("import logging\n", "CONFIG_VERSION = 13\nimport logging\n"),
        ("MINE_CONFIG = {", defined + "MINE_CONFIG = {"),
        ('"followers": False,', f'"followers": {value},'),
    )
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {"badges": True}}), encoding="utf-8"
    )
    assert _followers_get_streaks(config) is False

    loaded = runner._load_config(config)

    assert loaded.MINE_CONFIG["followers"] is True
    assert loaded.MINE_CONFIG.get("followers_watch_streak") is setting
    assert _followers_get_streaks(config) is False


@pytest.mark.parametrize("setting", ["False", "True", "None"])
def test_startup_migrations_keep_an_explicit_followers_watch_streak(tmp_path, setting):
    config = _legacy_thirteen_config(
        tmp_path,
        {"followers": True},
        mine_extra='\n    "followers_watch_streak": ' + setting + ",",
    )

    loaded = runner._load_config(config)

    assert loaded.MINE_CONFIG["followers"] is True
    assert repr(loaded.MINE_CONFIG["followers_watch_streak"]) == setting
