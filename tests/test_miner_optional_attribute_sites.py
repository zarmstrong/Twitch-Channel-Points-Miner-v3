"""Use sites of the miner's ws_pool and drop_badge_catalog that no other
test reaches: each community-points topic subscription, and the Drop badge
catalog thread's first log line (#282 types them with inline casts)."""

import ast
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner,
)


@pytest.fixture
def community_goal_defaults(monkeypatch):
    defaults = StreamerSettings(community_goals=True, chat=ChatPresence.NEVER)
    defaults.default()
    monkeypatch.setattr(Settings, "streamer_settings", defaults, raising=False)
    return defaults


def _miner(**extra):
    return SimpleNamespace(
        streamers=[],
        original_streamers=[],
        twitch=MagicMock(),
        ws_pool=MagicMock(),
        username="viewer",
        _record_daily_report_streamers=lambda streamers: None,
        _TwitchChannelPointsMiner__subscribe_user_drop_events=lambda **_: None,
        **extra,
    )


def _submitted_topics(miner):
    return [call.args[0].topic for call in miner.ws_pool.submit.call_args_list]


def test_added_streamer_with_community_goals_subscribes_to_them(
    community_goal_defaults,
):
    miner = _miner()

    TwitchChannelPointsMiner._add_streamers(miner, ["alice"])

    assert [streamer.username for streamer in miner.streamers] == ["alice"]
    assert "community-points-channel-v1" in _submitted_topics(miner)


def test_discovered_category_streamer_with_community_goals_subscribes_to_them(
    community_goal_defaults,
):
    miner = _miner()

    added = TwitchChannelPointsMiner._TwitchChannelPointsMiner__add_discovered_category_streamers(
        miner, ["alice"], [], ChatPresence.NEVER
    )

    assert added == 1
    assert [streamer.username for streamer in miner.streamers] == ["alice"]
    assert "community-points-channel-v1" in _submitted_topics(miner)


def test_tracked_followed_streamer_with_community_goals_subscribes_to_them(
    community_goal_defaults,
):
    miner = _miner()
    streamer = Streamer("alice", settings=community_goal_defaults)

    TwitchChannelPointsMiner._TwitchChannelPointsMiner__subscribe_streamer_topics(
        miner, streamer
    )

    assert "community-points-channel-v1" in _submitted_topics(miner)


def test_drop_badge_catalog_thread_logs_the_catalog_path(caplog):
    calls = []
    miner = SimpleNamespace(
        drop_badge_catalog=SimpleNamespace(path="/tmp/catalog/drop_badges.json"),
        _TwitchChannelPointsMiner__sync_drop_badge_catalog=lambda initial=False: (
            calls.append(("sync", initial))
        ),
        _TwitchChannelPointsMiner__run_badge_check=lambda: calls.append("check"),
    )

    with caplog.at_level(logging.INFO):
        TwitchChannelPointsMiner._TwitchChannelPointsMiner__drop_badge_catalog_loop(
            miner, 0
        )

    assert (
        "Starting Drop badge catalog check in the background: "
        "/tmp/catalog/drop_badges.json"
    ) in caplog.messages
    assert calls == [("sync", True), "check"]


def _named(node, name):
    """`name` as a bare name or as the last part of a dotted name."""
    return (isinstance(node, ast.Name) and node.id == name) or (
        isinstance(node, ast.Attribute) and node.attr == name
    )


def _is_ws_pool_cast(node):
    """A cast to WebSocketsPool, however cast and the type are spelled:
    `cast(...)`, `typing.cast(...)`, `t.cast(...)`, and the type as a bare
    name, a dotted name or a string forward reference."""
    if not (
        isinstance(node, ast.Call) and _named(node.func, "cast") and len(node.args) == 2
    ):
        return False
    target = node.args[0]
    return _named(target, "WebSocketsPool") or (
        isinstance(target, ast.Constant) and target.value == "WebSocketsPool"
    )


@pytest.mark.parametrize(
    "expression",
    [
        "cast(WebSocketsPool, miner.ws_pool)",
        "typing.cast(WebSocketsPool, miner.ws_pool)",
        "t.cast(WebSocketsPool, miner.ws_pool)",
        "cast(WebSocketsPool.WebSocketsPool, miner.ws_pool)",
        "typing.cast('WebSocketsPool', miner.ws_pool)",
    ],
)
def test_ws_pool_cast_matcher_sees_every_spelling(expression):
    """The source scan below can't be dodged by spelling the cast another way."""
    assert _is_ws_pool_cast(ast.parse(expression, mode="eval").body)


@pytest.mark.parametrize(
    "expression",
    ["cast(Other, miner.ws_pool)", "typing.cast(int, x)", "uncast(WebSocketsPool, x)"],
)
def test_ws_pool_cast_matcher_ignores_other_calls(expression):
    assert not _is_ws_pool_cast(ast.parse(expression, mode="eval").body)


def test_ws_pool_is_cast_only_in_the_module_level_accessor():
    """Use sites read ws_pool through _ws_pool(miner), not inline casts.

    It stays a module-level function, not a method: the tests above call the
    miner's methods on a SimpleNamespace miner, which has no such method."""
    # The package re-exports the class under the module's name.
    miner_module = sys.modules["TwitchChannelPointsMiner.TwitchChannelPointsMiner"]
    source = Path(str(miner_module.__file__)).read_text(encoding="utf-8")
    tree = ast.parse(source)

    accessors = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_ws_pool"
    ]
    assert len(accessors) == 1
    inside = [node for node in ast.walk(accessors[0]) if _is_ws_pool_cast(node)]
    assert len(inside) == 1
    everywhere = [node for node in ast.walk(tree) if _is_ws_pool_cast(node)]
    assert everywhere == inside

    pool = object()
    assert miner_module._ws_pool(SimpleNamespace(ws_pool=pool)) is pool
