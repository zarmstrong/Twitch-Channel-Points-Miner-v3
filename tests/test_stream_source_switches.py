"""The Config tab's stream source switches show what the miner runs (#419)."""

import importlib
import json
import logging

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
        StreamerSource.STREAMERS: True,
        StreamerSource.FOLLOWERS: mine.get("followers") is True,
        StreamerSource.CATEGORIES: True,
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


def _started(monkeypatch, config):
    """Run the miner's startup on config.py up to the streamer load.

    Returns the miner, the usernames it loaded, and whether it asked Twitch
    for the followed channels.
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
                    "followers",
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

    miner, loaded, asked_for_followers = _started(monkeypatch, config)

    assert sources["streamers"] is True
    assert {"one", "two"} <= set(loaded)
    assert sources["followers"] is asked_for_followers
    assert ("followed" in loaded) is sources["followers"]
    assert sources["badges"] is miner.auto_mine_badge_drops
    assert sources["wildcard_categories"] is miner.wildcard_categories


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
    # A toggle without an order runs the sources in the order master's save
    # gave them: Streamers and Categories stay where the list puts them.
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

    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    kept = "STREAMERS" if name == "categories" else "CATEGORIES"
    assert priority == [getattr(StreamerSource, kept)]
    assert read_managed_web_config(config)["sources"][name] is True
    assert any(
        record.levelno == logging.WARNING
        and f"the {name} stream source" in record.message
        and "still mines it" in record.message
        for record in caplog.records
    )


def test_ordered_save_keeps_left_out_always_on_sources_where_dragged(tmp_path):
    # The payload can leave the always-on sources out of its values.
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, _priority("BADGES")))

    update_managed_web_config(
        config,
        {"action": "update_sources", "values": {"badges": True}, "order": _ORDER},
    )

    priority = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]
    assert priority == [
        StreamerSource.BADGES,
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
    ]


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
            '    "followers": True,\n'
            '    "wildcard_categories": True,\n'
            '    "category_drops_override_streamers": True,\n'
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
    # Saving what the dashboard shows keeps every setting on.
    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": {
                name: result["sources"][name]
                for name in ("followers", "badges", "wildcard_categories")
            },
            "order": result["source_order"],
            "category_drops_override_streamers": result[
                "category_drops_override_streamers"
            ],
        },
    )
    executed = _executed_config(config)["MINE_CONFIG"]
    for key in (
        "followers",
        "auto_mine_badge_drops",
        "wildcard_categories",
        "category_drops_override_streamers",
    ):
        assert executed[key] is True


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


@pytest.mark.parametrize(
    "order",
    [
        ["followers", "badges", "streamers", "categories", "wildcard_categories"],
        ["badges", "streamers", "followers", "wildcard_categories", "categories"],
    ],
    ids=["followers-first", "after-followers-reordered"],
)
def test_save_refuses_an_order_followers_left_out_cannot_give(tmp_path, order):
    config = _followers_left_out_config(tmp_path)
    before = config.read_bytes()

    with pytest.raises(ConfigEditError, match="leaves StreamerSource.FOLLOWERS out"):
        _save_shown(config, order=order)

    assert config.read_bytes() == before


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
