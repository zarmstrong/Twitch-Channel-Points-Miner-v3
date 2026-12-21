"""A save that reverts a failed Badge campaigns reload (#606).

The config watcher publishes MINE_CONFIG["auto_mine_badge_drops"] into the
shared MINE_CONFIG and then calls refresh_badge_drops, which switches the
miner before its later steps. When one of those steps raises, the next save
that goes back to the last applied value must still refresh: by new bytes (a
semantic revert) or by the exact bytes last applied (the same digest).
Followers get the same repair in #624 (#604).
"""

import threading
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner import runner
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from tests.test_runner import _blacklist_config
from tests.test_source_switch_reload import (
    _badge,
    _badge_miner,
    _names,
    _raise_once,
    _TopicPool,
)
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

_MANGLED = "_TwitchChannelPointsMiner__"

# By pass, the digest of the file saved then: the failed save, then its
# revert, as new bytes or as the bytes last applied; two more polls of it.
REVERTS = {
    "new digest": [b"d1", b"d2", b"d2", b"d2"],
    "same digest": [b"d1", b"d0", b"d0", b"d0"],
}


def _drive(monkeypatch, miner, initial, failed, restored, digests):
    """Run the config watcher over `digests` (one poll each), loading a
    config built by `failed()` for b"d1" and by `restored()` for the others.
    Returns the digests it loaded."""
    initial.__loaded_digest__ = b"d0"
    tick = [0]
    loads = []
    # time.sleep is patched for every thread: only the watcher's polls count.
    watcher = threading.current_thread()

    def sleep(_interval):
        if threading.current_thread() is not watcher:
            return
        tick[0] += 1
        # The poll after this sleep still runs: stop on the last digest.
        if tick[0] >= len(digests):
            # A badge check a pass started finishes first: it adds nothing
            # once the miner stops running.
            for thread in list(getattr(miner, "badge_check_threads", None) or ()):
                thread.join(timeout=5)
                assert not thread.is_alive()
            miner.running = False

    def load_config(_path):
        digest = digests[tick[0] - 1]
        loads.append(digest)
        return failed() if digest == b"d1" else restored()

    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: digests[tick[0] - 1])
    monkeypatch.setattr(runner, "_load_config", load_config)
    runner._watch_config("config.py", miner, initial, 1)
    return loads


def _counting(monkeypatch, name, calls):
    """Count calls of the miner method `name`, keeping what it does."""
    original = getattr(TwitchChannelPointsMiner, name)

    def counted(self, *args, **kwargs):
        calls.append(name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(TwitchChannelPointsMiner, name, counted)


def _fail_once(monkeypatch, private_name):
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        _MANGLED + private_name,
        _raise_once(getattr(TwitchChannelPointsMiner, _MANGLED + private_name)),
    )


@pytest.mark.parametrize("digests", REVERTS.values(), ids=REVERTS.keys())
def test_badges_turned_back_on_after_a_failed_turn_off(monkeypatch, digests):
    # Turned off, refresh_badge_drops switches the badge campaigns off and
    # then raises; the next save turns them on again: a badge check runs
    # with them on, as a turn-on asks for.
    miner = _badge_miner(True)
    miner.streamers[:] = [_badge("allchannel")]
    miner.original_streamers[:] = [1]
    _fail_once(monkeypatch, "reconcile_badge_campaign_streamers")
    calls = []
    _counting(monkeypatch, "refresh_badge_drops", calls)
    initial = _blacklist_config([], (), auto_mine_badge_drops=True)

    loads = _drive(
        monkeypatch,
        miner,
        initial,
        lambda: _blacklist_config([], (), auto_mine_badge_drops=False),
        lambda: _blacklist_config([], (), auto_mine_badge_drops=True),
        digests,
    )
    miner.badge_check_thread.join(timeout=5)

    assert miner.auto_mine_badge_drops is True
    assert initial.MINE_CONFIG["auto_mine_badge_drops"] is True
    assert not miner.badge_check_thread.is_alive()
    assert sorted(_names(miner)) == ["allchannel", "allowedchannel", "blacklisted"]
    assert calls == ["refresh_badge_drops"] * 2
    assert loads == digests[:2]


@pytest.mark.parametrize("digests", REVERTS.values(), ids=REVERTS.keys())
def test_badges_turned_back_off_after_a_failed_turn_on(monkeypatch, digests):
    # Turned on, refresh_badge_drops switches the badge campaigns on and
    # then raises starting the check; the next save turns them off again:
    # the channels a badge campaign loaded are retired.
    miner = _badge_miner(False)
    only = _badge("only")
    miner.streamers[:] = [only]
    miner.original_streamers[:] = [1]
    _fail_once(monkeypatch, "start_badge_check")
    calls = []
    _counting(monkeypatch, "refresh_badge_drops", calls)
    initial = _blacklist_config([], (), auto_mine_badge_drops=False)

    loads = _drive(
        monkeypatch,
        miner,
        initial,
        lambda: _blacklist_config([], (), auto_mine_badge_drops=True),
        lambda: _blacklist_config([], (), auto_mine_badge_drops=False),
        digests,
    )

    assert miner.auto_mine_badge_drops is False
    assert initial.MINE_CONFIG["auto_mine_badge_drops"] is False
    assert _names(miner) == []
    assert miner.ws_pool.removed == ["only"]
    assert calls == ["refresh_badge_drops"] * 2
    assert loads == digests[:2]


def _fake_miner(calls, refresh_followers):
    return SimpleNamespace(
        running=True,
        ws_pool=object(),
        add_streamers=lambda _items: None,
        remove_streamers=lambda _items: None,
        refresh_categories=lambda _config: calls.append("categories"),
        refresh_followers=refresh_followers,
        refresh_badge_drops=lambda _config, check=False: calls.append(
            ("badges", check)
        ),
    )


def _source_config(**mine):
    return SimpleNamespace(
        STREAMERS=[Streamer("one")],
        MINER_CONFIG={},
        ANALYTICS_CONFIG=None,
        MINE_CONFIG={"categories": ["rust"], **mine},
    )


def test_a_reverted_badge_turn_on_that_raised_rechecks_the_categories(monkeypatch):
    # refresh_badge_drops raised turning the badge campaigns on, after it
    # may have loaded badge channels: turned off again, the channels it
    # retires are looked for in the categories, as for Followers.
    calls = []

    def refresh_badge_drops(config, check=False):
        calls.append(("badges", config["auto_mine_badge_drops"], check))
        if config["auto_mine_badge_drops"] is True:
            raise RuntimeError("Twitch is down")

    miner = _fake_miner(calls, lambda _config, reload=False: True)
    miner.refresh_badge_drops = refresh_badge_drops
    initial = _source_config(auto_mine_badge_drops=False)

    _drive(
        monkeypatch,
        miner,
        initial,
        lambda: _source_config(auto_mine_badge_drops=True),
        lambda: _source_config(auto_mine_badge_drops=False),
        REVERTS["new digest"],
    )

    assert initial.MINE_CONFIG["auto_mine_badge_drops"] is False
    assert calls == [("badges", True, True), ("badges", False, False), "categories"]


def _subscribed(miner, pool):
    """Every channel topic is bound to a tracked object."""
    current = list(miner.streamers)
    return all(
        any(topic.streamer is streamer for streamer in current)
        for topic in pool.topics
        if getattr(topic, "streamer", None) is not None
    )


def test_a_badge_turn_off_whose_topic_removal_raises_still_retires_every_channel():
    # Removing the first channel's topics raises after they are gone: both
    # badge channels still leave the lists, the second is torn down too, and
    # the error is raised for the watcher to retry.
    from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic

    miner = _badge_miner(True)
    first, second = _badge("first"), _badge("second")
    kept = _badge("kept", from_followers=True)
    miner.streamers[:] = [first, kept, second]
    miner.original_streamers[:] = [1, 2, 3]
    pool = miner.ws_pool = _TopicPool(fail_for={"first"})
    for streamer in (first, kept, second):
        streamer.channel_id = "id-" + streamer.username
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))

    with pytest.raises(RuntimeError, match="websocket close failure"):
        miner.refresh_badge_drops({"auto_mine_badge_drops": False})

    assert miner.auto_mine_badge_drops is False
    assert _names(miner) == ["kept"]
    assert miner.original_streamers == [2]
    assert [topic.streamer.username for topic in pool.topics] == ["kept"]


@pytest.mark.parametrize("digests", REVERTS.values(), ids=REVERTS.keys())
def test_badges_turned_back_on_after_a_partial_teardown_rebuild_the_channel(
    monkeypatch, digests
):
    # The turn-off removes a badge channel's topics, then the removal
    # raises. Turned back on, the badge check adds that channel again as a
    # new, subscribed object: none is left tracked without its topics.
    from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic

    miner = _badge_miner(True)
    old = _badge("allchannel")
    old.channel_id = "id-allchannel"
    miner.streamers[:] = [old]
    miner.original_streamers[:] = [1]
    pool = miner.ws_pool = _TopicPool(fail_for={"allchannel"})
    pool.submit(PubsubTopic("video-playback-by-id", streamer=old))
    initial = _blacklist_config([], (), auto_mine_badge_drops=True)

    _drive(
        monkeypatch,
        miner,
        initial,
        lambda: _blacklist_config([], (), auto_mine_badge_drops=False),
        lambda: _blacklist_config([], (), auto_mine_badge_drops=True),
        digests,
    )

    assert miner.auto_mine_badge_drops is True
    assert sorted(_names(miner)) == ["allchannel", "allowedchannel", "blacklisted"]
    assert old not in list(miner.streamers)
    assert _subscribed(miner, pool)
    assert sorted(
        topic.streamer.username
        for topic in pool.topics
        if topic.topic == "video-playback-by-id"
    ) == ["allchannel", "allowedchannel", "blacklisted"]
