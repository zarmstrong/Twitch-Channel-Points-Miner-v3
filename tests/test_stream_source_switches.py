"""A source left out of streamer_source_priority is off (#419).

The Config tab's Stream sources switches save by adding or removing
members of the priority list, so the miner must not mine a source the list
leaves out, at startup or on a config reload.
"""

import importlib
import json
import logging
import threading
from types import SimpleNamespace

import pytest
from test_wildcard_categories import FakeTwitch, _bare_miner
from test_web_config import _edited_config

from TwitchChannelPointsMiner.classes.Settings import StreamerSource
from TwitchChannelPointsMiner.config_migration import CONFIG_VERSION
from TwitchChannelPointsMiner.runner import _load_config
from TwitchChannelPointsMiner.config_editor import (
    ConfigEditError,
    read_managed_web_config,
    update_managed_web_config,
)
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
    _source_listed,
)

# The package exports the class under the module's name.
miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)
ALL_SOURCES = list(StreamerSource)


class _FakeTwitch(FakeTwitch):
    def filter_categories_with_active_drops(self, categories, **kwargs):
        # Only the categories asked about, like the real lookup.
        self.filter_calls.append({"categories": list(categories), **kwargs})
        return [c for c in self.eligible_categories if c in categories]


class _Loaded(Exception):
    """Raised once startup has built its streamers."""


def _started(monkeypatch, priority, followed=("followed",), **run_kwargs):
    """Run startup up to the streamer load and return (miner, usernames)."""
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
    twitch = _FakeTwitch(eligible_categories=["gamex"], wildcard_categories=["wild"])
    twitch.followers_calls = 0

    def get_followers(order=None):
        twitch.followers_calls += 1
        return list(followed)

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
    miner.configured_source_priority = priority
    with pytest.raises(_Loaded):
        miner.run(drop_badge_catalog=False, **run_kwargs)
    return miner, sorted(loaded)


@pytest.mark.parametrize(
    "priority, expected",
    [
        (None, set(ALL_SOURCES)),
        ([], set(ALL_SOURCES)),
        ((), set(ALL_SOURCES)),
        # A list with no StreamerSource in it is the default order too.
        (["STREAMERS"], set(ALL_SOURCES)),
        ([StreamerSource.FOLLOWERS], {StreamerSource.FOLLOWERS}),
        (
            (StreamerSource.BADGES, "junk", StreamerSource.STREAMERS),
            {StreamerSource.BADGES, StreamerSource.STREAMERS},
        ),
    ],
)
def test_source_listed(priority, expected):
    assert {s for s in ALL_SOURCES if _source_listed(priority, s)} == expected


def test_followers_source_enabled_keeps_its_meaning():
    miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
    miner.configured_source_priority = [StreamerSource.STREAMERS]
    assert miner._followers_source_enabled() is False
    miner.configured_source_priority = None
    assert miner._followers_source_enabled() is True


def test_startup_mines_every_source_with_the_default_order(monkeypatch):
    miner, loaded = _started(
        monkeypatch,
        None,
        streamers=["alice"],
        followers=True,
        categories=["gamex"],
    )

    assert loaded == ["alice", "followed", "gamex-streamer"]
    assert miner.twitch.configured_category_slugs == {"gamex"}


def test_startup_skips_streamers_and_categories_left_out(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    miner, loaded = _started(
        monkeypatch,
        [StreamerSource.FOLLOWERS, StreamerSource.BADGES],
        streamers=["alice", "bob"],
        followers=True,
        categories=["gamex"],
    )

    assert loaded == ["followed"]
    assert [call["categories"] for call in miner.twitch.filter_calls] in ([], [[]])
    # Still the games category_drops_override_streamers prefers.
    assert miner.twitch.configured_category_slugs == {"gamex"}
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "STREAMERS is off" in record.getMessage()
        and "2 channels in STREAMERS" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )
    assert any(
        "CATEGORIES is off" in message and "1 configured category" in message
        for message in messages
    )


def test_startup_keeps_a_configured_streamer_that_is_also_followed(monkeypatch):
    # STREAMERS off: the channel still comes from FOLLOWERS, but isn't
    # treated as explicitly configured.
    miner, loaded = _started(
        monkeypatch,
        [StreamerSource.FOLLOWERS],
        followed=("alice",),
        streamers=["alice"],
        followers=True,
    )

    assert loaded == ["alice"]
    assert miner.streamers[0].explicitly_configured is False
    assert miner.streamers[0].from_followers is True


def test_startup_skips_followers_left_out(monkeypatch):
    miner, loaded = _started(
        monkeypatch,
        [StreamerSource.STREAMERS],
        streamers=["alice"],
        followers=True,
    )

    assert loaded == ["alice"]
    assert miner.twitch.followers_calls == 0


def test_startup_turns_off_badges_and_wildcard_left_out(monkeypatch):
    miner, loaded = _started(
        monkeypatch,
        [StreamerSource.STREAMERS],
        streamers=["alice"],
        auto_mine_badge_drops=True,
        wildcard_categories=True,
    )

    assert loaded == ["alice"]
    assert miner.auto_mine_badge_drops is False
    assert miner.wildcard_categories is False
    assert miner.twitch.wildcard_calls == []


def test_startup_keeps_badges_and_wildcard_flags_when_listed(monkeypatch):
    miner, _ = _started(
        monkeypatch,
        [StreamerSource.BADGES, StreamerSource.WILDCARD_CATEGORIES],
        auto_mine_badge_drops=True,
        wildcard_categories=True,
    )

    assert miner.auto_mine_badge_drops is True
    assert miner.wildcard_categories is True
    assert len(miner.twitch.wildcard_calls) == 1


def _reload_miner(priority):
    twitch = _FakeTwitch(eligible_categories=["gamex"], wildcard_categories=["wild"])
    twitch.configured_category_slugs = set()
    miner = _bare_miner(twitch)
    miner.configured_source_priority = priority
    return miner


def test_category_reload_skips_categories_left_out():
    miner = _reload_miner([StreamerSource.STREAMERS])

    miner.refresh_categories({"categories": ["gamex"], "wildcard_categories": True})

    assert [call["categories"] for call in miner.twitch.filter_calls] in ([], [[]])
    assert miner.twitch.wildcard_calls == []
    # Still the games category_drops_override_streamers prefers.
    assert miner.twitch.configured_category_slugs == {"gamex"}
    assert miner.wildcard_categories is False
    assert miner.streamers == []


def test_category_reload_still_applies_listed_categories():
    miner = _reload_miner([StreamerSource.CATEGORIES])

    miner.refresh_categories({"categories": ["gamex"]})

    assert len(miner.twitch.filter_calls) == 1
    assert miner.twitch.configured_category_slugs == {"gamex"}
    assert [streamer.username for streamer in miner.streamers] == ["gamex-streamer"]


def test_category_reload_does_not_change_the_caller_config():
    miner = _reload_miner([StreamerSource.STREAMERS])
    mine_config = {"categories": ["gamex"], "wildcard_categories": True}

    miner.refresh_categories(mine_config)

    assert mine_config == {"categories": ["gamex"], "wildcard_categories": True}


@pytest.mark.parametrize("method", ["add_streamers", "remove_streamers"])
def test_streamers_reload_is_ignored_while_the_source_is_off(method):
    # No _add_streamers or lock: reaching them would raise.
    tracked = SimpleNamespace(username="alice")
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        configured_source_priority=[StreamerSource.FOLLOWERS],
        streamers=[tracked],
    )

    getattr(TwitchChannelPointsMiner, method)(miner, ["alice"])

    assert miner.streamers == [tracked]


def test_streamers_reload_still_adds_while_the_source_is_on():
    added = []
    miner = SimpleNamespace(
        running=True,
        ws_pool=object(),
        configured_source_priority=[StreamerSource.STREAMERS],
        config_reload_lock=threading.Lock(),
        _add_streamers=added.extend,
    )

    TwitchChannelPointsMiner.add_streamers(miner, ["alice"])

    assert added == ["alice"]


_PRIORITY = "[StreamerSource.STREAMERS, StreamerSource.CATEGORIES]"


_FLAGS = {
    StreamerSource.FOLLOWERS: "followers",
    StreamerSource.BADGES: "auto_mine_badge_drops",
    StreamerSource.WILDCARD_CATEGORIES: "wildcard_categories",
}
_SWITCHES = {
    StreamerSource.STREAMERS: "streamers",
    StreamerSource.FOLLOWERS: "followers",
    StreamerSource.CATEGORIES: "categories",
    StreamerSource.BADGES: "badges",
    StreamerSource.WILDCARD_CATEGORIES: "wildcard_categories",
}


def _versioned_config(path, *replacements, version=CONFIG_VERSION):
    """The example config with a CONFIG_VERSION, so loading it migrates
    only what that version lacks."""
    _edited_config(path, *replacements)
    path.write_text(
        f"CONFIG_VERSION = {version}\n" + path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )


def _mined_sources(loaded):
    """The sources the miner runs for a loaded config module."""
    configured = loaded.MINER_CONFIG.get("streamer_source_priority")
    return {
        source
        for source in StreamerSource
        if _source_listed(configured, source)
        and (source not in _FLAGS or loaded.MINE_CONFIG.get(_FLAGS[source]) is True)
    }


@pytest.mark.parametrize(
    "priority",
    [
        "[StreamerSource.FOLLOWERS]",
        "[StreamerSource.CATEGORIES, StreamerSource.BADGES]",
        "[StreamerSource.STREAMERS]",
        "[StreamerSource.STREAMERS, StreamerSource.FOLLOWERS, "
        "StreamerSource.WILDCARD_CATEGORIES]",
        "[]",
        "None",
        # Entries that aren't StreamerSource members count for neither.
        '[StreamerSource.STREAMERS, "CATEGORIES"]',
        '["STREAMERS"]',
    ],
)
def test_dashboard_switches_match_what_the_miner_mines(tmp_path, priority):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (_PRIORITY, priority),
        ('"followers": False,', '"followers": True,'),
        ('"auto_mine_badge_drops": False,', '"auto_mine_badge_drops": True,'),
    )

    # The real loader, with its migrations, as the miner starts.
    loaded = _load_config(config)
    sources = read_sources(config)

    # The example config has STREAMERS and categories, and the flags are on,
    # so each switch is on exactly when the miner mines that source.
    assert {
        source for source, name in _SWITCHES.items() if sources[name] is True
    } == _mined_sources(loaded)


@pytest.mark.parametrize("version", [7, 8, 12, CONFIG_VERSION])
def test_schema_migration_keeps_a_source_switched_off(tmp_path, version):
    # From version 7 on, the dashboard may have written the list.
    config = tmp_path / "config.py"
    _versioned_config(
        config, (_PRIORITY, "[StreamerSource.FOLLOWERS]"), version=version
    )

    loaded = _load_config(config)

    expected = [StreamerSource.FOLLOWERS]
    if version < 8:
        # Wildcard categories didn't exist yet; their flag defaults to off.
        expected.append(StreamerSource.WILDCARD_CATEGORIES)
    assert loaded.MINER_CONFIG["streamer_source_priority"] == expected
    assert loaded.MINE_CONFIG.get("wildcard_categories", False) is False
    assert not _source_listed(expected, StreamerSource.STREAMERS)
    assert read_sources(config)["streamers"] is False


@pytest.mark.parametrize("version", [None, 1, 6])
def test_schema_migration_completes_a_list_only_the_user_wrote(tmp_path, version):
    # Before version 7 the miner ran every source a list left out, so the
    # migration keeps them running.
    config = tmp_path / "config.py"
    if version is None:
        _edited_config(config, (_PRIORITY, "[StreamerSource.FOLLOWERS]"))
    else:
        _versioned_config(
            config, (_PRIORITY, "[StreamerSource.FOLLOWERS]"), version=version
        )

    loaded = _load_config(config)

    assert loaded.MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.FOLLOWERS,
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


def test_a_legacy_dashboard_switch_survives_loading(tmp_path):
    config = tmp_path / "config.py"
    _versioned_config(config, version=6)
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {"streamers": False}}), encoding="utf-8"
    )

    loaded = _load_config(config)

    assert StreamerSource.STREAMERS not in _mined_sources(loaded)
    assert StreamerSource.CATEGORIES in _mined_sources(loaded)
    assert read_sources(config)["streamers"] is False


def test_turning_off_every_source_is_refused(tmp_path):
    config = tmp_path / "config.py"
    before = _edited_config(config)

    with pytest.raises(ConfigEditError, match="at least one stream source"):
        update_managed_web_config(
            config,
            {
                "action": "update_sources",
                "values": {name: False for name in read_sources(config)},
                "order": list(read_sources(config)),
            },
        )

    assert config.read_bytes() == before


def test_turning_off_the_last_source_is_refused(tmp_path):
    config = tmp_path / "config.py"
    before = _edited_config(config, (_PRIORITY, "[StreamerSource.STREAMERS]"))

    with pytest.raises(ConfigEditError, match="at least one stream source"):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {"streamers": False}}
        )

    assert config.read_bytes() == before


def test_a_migration_with_every_source_off_still_starts(tmp_path, caplog):
    # Refusing it would stop the miner from starting, and [] would turn
    # every source on: the list written mines nothing.
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            '"auto_mine_badge_drops": False,',
            '"auto_mine_badge_drops": False,\n    "wildcard_categories": True,',
        ),
    )
    names = list(read_sources(config))
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {name: False for name in names}}), encoding="utf-8"
    )

    loaded = _load_config(config)

    assert loaded.MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.WILDCARD_CATEGORIES
    ]
    assert _mined_sources(loaded) == set()
    assert not any(read_sources(config).values())
    assert any(
        "turned every stream source off" in record.getMessage()
        and record.levelno == logging.WARNING
        for record in caplog.records
    )


def test_a_migration_turning_off_the_listed_sources_mines_nothing(tmp_path):
    # Only the listed sources are turned off, while followers is on but
    # not listed: the written list must not turn followers on.
    config = tmp_path / "config.py"
    _versioned_config(config, ('"followers": False,', '"followers": True,'))
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {"streamers": False, "categories": False}}),
        encoding="utf-8",
    )

    loaded = _load_config(config)

    assert _mined_sources(loaded) == set()
    assert not any(read_sources(config).values())


@pytest.mark.parametrize("version", [7, 12])
@pytest.mark.parametrize("priority", ["[]", '["STREAMERS"]'])
def test_schema_migration_keeps_a_list_without_sources_meaning_all(
    tmp_path, version, priority
):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (_PRIORITY, priority),
        ('"followers": False,', '"followers": True,'),
        version=version,
    )

    loaded = _load_config(config)

    assert {
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
    } <= _mined_sources(loaded)


_VARIABLE_PRIORITY = """\
SOURCES = [StreamerSource.FOLLOWERS]
MINER_CONFIG = {"""


def test_dashboard_reads_a_priority_kept_in_a_variable(tmp_path):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        ("MINER_CONFIG = {", _VARIABLE_PRIORITY),
        (_PRIORITY, "SOURCES"),
        ('"followers": False,', '"followers": True,'),
    )

    loaded = _load_config(config)
    result = read_managed_web_config(config)

    assert (
        {source for source, name in _SWITCHES.items() if result["sources"][name]}
        == _mined_sources(loaded)
        == {StreamerSource.FOLLOWERS}
    )
    # The save would change the variable's use, not its list: refused, and
    # the dashboard says so.
    assert result["sources_editable"] is False
    with pytest.raises(ConfigEditError):
        update_managed_web_config(
            config, {"action": "update_sources", "values": {"streamers": True}}
        )


def test_a_plain_priority_list_is_editable(tmp_path):
    config = tmp_path / "config.py"
    _versioned_config(config)

    assert read_managed_web_config(config)["sources_editable"] is True


def test_a_repeated_source_is_one_row_and_saves(tmp_path):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (_PRIORITY, "[StreamerSource.FOLLOWERS, StreamerSource.FOLLOWERS]"),
        ('"followers": False,', '"followers": True,'),
    )
    order = read_managed_web_config(config)["source_order"]
    assert sorted(order) == sorted(_SWITCHES.values())

    # What the dashboard's save sends: every row, in the order shown.
    result = update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": {name: name == "followers" for name in order},
            "order": order,
        },
    )

    assert result["source_order"] == order
    assert _load_config(config).MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.FOLLOWERS
    ]


def test_categories_switch_stays_on_with_no_categories(tmp_path):
    # Saving writes only the priority, so the unchanged form must keep the
    # source for when categories are added.
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (_PRIORITY, "[StreamerSource.CATEGORIES]"),
        ('"categories": ["alpha", "beta"],', '"categories": [],'),
    )
    result = read_managed_web_config(config)
    assert result["sources"]["categories"] is True

    update_managed_web_config(
        config,
        {
            "action": "update_sources",
            "values": result["sources"],
            "order": result["source_order"],
        },
    )

    assert _load_config(config).MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.CATEGORIES
    ]


def test_a_priority_set_through_unpacking_is_not_editable(tmp_path):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            f'"streamer_source_priority": {_PRIORITY},',
            '**{"streamer_source_priority": [StreamerSource.FOLLOWERS]},',
        ),
    )

    assert read_managed_web_config(config)["sources_editable"] is False


@pytest.mark.parametrize(
    "priority",
    [
        "tuple([StreamerSource.STREAMERS])",
        "[StreamerSource.STREAMERS] + []",
    ],
)
def test_schema_migration_warns_about_a_list_it_cannot_complete(
    tmp_path, caplog, priority
):
    config = tmp_path / "config.py"
    _versioned_config(config, (_PRIORITY, priority), version=6)

    with caplog.at_level(logging.WARNING):
        _load_config(config)

    assert any(
        "way the migration can't read" in record.getMessage()
        and "StreamerSource.CATEGORIES" in record.getMessage()
        for record in caplog.records
    )


def test_schema_migration_warns_about_a_priority_unpacked_into_the_config(
    tmp_path, caplog
):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            f'"streamer_source_priority": {_PRIORITY},',
            '**{"streamer_source_priority": [StreamerSource.STREAMERS]},',
        ),
        version=6,
    )

    with caplog.at_level(logging.WARNING):
        _load_config(config)

    assert "way the migration can't read" in caplog.text


def test_schema_migration_completes_the_entry_the_miner_uses(tmp_path):
    # Python keeps the last of repeated keys.
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            f'"streamer_source_priority": {_PRIORITY},',
            f'"streamer_source_priority": {_PRIORITY},\n'
            '    "streamer_source_priority": [StreamerSource.FOLLOWERS],',
        ),
        version=6,
    )

    loaded = _load_config(config)

    assert loaded.MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.FOLLOWERS,
        StreamerSource.STREAMERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


def test_schema_migration_does_not_complete_a_list_unpacked_over(tmp_path, caplog):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            f'"streamer_source_priority": {_PRIORITY},',
            f'"streamer_source_priority": {_PRIORITY},\n'
            '    **{"streamer_source_priority": [StreamerSource.FOLLOWERS]},',
        ),
        version=6,
    )

    with caplog.at_level(logging.WARNING):
        _load_config(config)

    assert "way the migration can't read" in caplog.text
    assert f'"streamer_source_priority": {_PRIORITY},' in config.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    "unrelated",
    ['**{"enable_analytics": False},', "**{},"],
)
def test_schema_migration_completes_a_list_despite_unrelated_unpacking(
    tmp_path, caplog, unrelated
):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        (
            f'"streamer_source_priority": {_PRIORITY},',
            '"streamer_source_priority": [StreamerSource.STREAMERS],\n'
            f"    {unrelated}",
        ),
        version=6,
    )

    with caplog.at_level(logging.WARNING):
        loaded = _load_config(config)

    assert "way the migration can't read" not in caplog.text
    assert loaded.MINER_CONFIG["streamer_source_priority"] == [
        StreamerSource.STREAMERS,
        StreamerSource.FOLLOWERS,
        StreamerSource.CATEGORIES,
        StreamerSource.BADGES,
        StreamerSource.WILDCARD_CATEGORIES,
    ]


@pytest.mark.parametrize(
    "later",
    ["**OTHER,", '**{"streamer_source_priority": None},', "**{1: 2},"],
)
def test_schema_migration_warns_about_unpacking_that_may_set_the_list(
    tmp_path, caplog, later
):
    config = tmp_path / "config.py"
    _versioned_config(
        config,
        ("MINER_CONFIG = {", "OTHER = {}\nMINER_CONFIG = {"),
        (
            f'"streamer_source_priority": {_PRIORITY},',
            '"streamer_source_priority": [StreamerSource.STREAMERS],\n' f"    {later}",
        ),
        version=6,
    )

    with caplog.at_level(logging.WARNING):
        _load_config(config)

    assert "way the migration can't read" in caplog.text


@pytest.mark.parametrize("priority", ["None", _PRIORITY])
def test_schema_migration_reads_a_plain_or_missing_list_quietly(
    tmp_path, caplog, priority
):
    config = tmp_path / "config.py"
    _versioned_config(config, (_PRIORITY, priority), version=6)

    with caplog.at_level(logging.WARNING):
        _load_config(config)

    assert "way the migration can't read" not in caplog.text


def read_sources(config):
    return read_managed_web_config(config)["sources"]
