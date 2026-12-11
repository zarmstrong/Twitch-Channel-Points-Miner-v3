"""Use sites of the miner's ws_pool and drop_badge_catalog that no other
test reaches: each community-points topic subscription, and the Drop badge
catalog thread's first log line (#282 types them with inline casts)."""

import logging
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
        _TwitchChannelPointsMiner__subscribe_user_drop_events=lambda: None,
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
