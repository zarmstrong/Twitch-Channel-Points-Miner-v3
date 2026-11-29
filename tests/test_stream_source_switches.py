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
from test_web_config import _edited_config, _executed_config

from TwitchChannelPointsMiner.classes.Settings import StreamerSource
from TwitchChannelPointsMiner.config_editor import (
    ConfigEditError,
    migrate_web_config,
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
    assert miner.twitch.configured_category_slugs == set()
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "STREAMERS is off" in message and "2 channels in STREAMERS" in message
        for message in messages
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
    assert miner.twitch.configured_category_slugs == set()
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


@pytest.mark.parametrize(
    "priority",
    [
        "[StreamerSource.FOLLOWERS]",
        "[StreamerSource.CATEGORIES, StreamerSource.BADGES]",
        "[StreamerSource.STREAMERS]",
        "[]",
        "None",
    ],
)
def test_dashboard_switches_match_what_the_miner_mines(tmp_path, priority):
    config = tmp_path / "config.py"
    _edited_config(config, (_PRIORITY, priority))

    sources = read_managed_web_config(config)["sources"]
    configured = _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"]

    # The example config has STREAMERS and categories, so each switch is on
    # exactly when the miner mines that source.
    assert sources["streamers"] is _source_listed(configured, StreamerSource.STREAMERS)
    assert sources["categories"] is _source_listed(
        configured, StreamerSource.CATEGORIES
    )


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


def test_a_migration_with_every_source_off_still_starts(tmp_path):
    # Refusing it would stop the miner from starting; it keeps writing the
    # empty list it wrote before.
    config = tmp_path / "config.py"
    _edited_config(config)
    names = list(read_sources(config))
    (tmp_path / "web-config.json").write_text(
        json.dumps({"sources": {name: False for name in names}}), encoding="utf-8"
    )

    migrate_web_config(config)

    assert _executed_config(config)["MINER_CONFIG"]["streamer_source_priority"] == []


def read_sources(config):
    return read_managed_web_config(config)["sources"]
