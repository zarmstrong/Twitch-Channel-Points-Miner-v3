"""A config reload applies the Followers and Badge campaigns switches (#443).

The config watcher (runner._watch_config) calls refresh_followers and
refresh_badge_drops when MINE_CONFIG["followers"],
["followers_watch_streak"] or ["auto_mine_badge_drops"] change; these tests
drive those miner methods and compare what they leave with what startup
loads.
"""

import importlib
import itertools
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.test_auto_mine_badge_drops import FakeCatalog
from tests.test_auto_mine_badge_drops import FakeTwitch as BadgeTwitch
from tests.test_wildcard_categories import FakeIrcChat, FakeTwitch, _bare_miner
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Settings import (
    FollowersOrder,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.classes.WebSocketsPool import WebSocketsPool
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import TwitchChannelPointsMiner

# The package exports the class under the module's name.
miner_module = importlib.import_module(
    "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
)


def _followers_twitch(followed=("alpha", "beta", "listed", "found", "banned")):
    twitch = FakeTwitch(eligible_categories=[], wildcard_categories=[])
    twitch.follower_requests = []

    def get_followers(order=None, none_on_error=False):
        twitch.follower_requests.append(order)
        return list(followed)

    twitch.get_followers = get_followers
    return twitch


def _miner(twitch, streamers=(), followers=False, watch_streak=None):
    miner = _bare_miner(twitch)
    miner.running = True
    miner.watch_streak_cache = None
    miner.followers_enabled = followers
    miner.followers_watch_streak = watch_streak
    miner.configured_source_priority = None
    miner.followed_usernames = frozenset(
        streamer.username for streamer in streamers if streamer.from_followers
    )
    miner.streamers[:] = list(streamers)
    miner.original_streamers[:] = [100 + index for index in range(len(streamers))]
    return miner


def _names(miner):
    return [streamer.username for streamer in miner.streamers]


def _explicit(username):
    streamer = Streamer(username, settings=StreamerSettings(watch_streak=True))
    streamer.explicitly_configured = True
    return streamer


def _category(username):
    return Streamer(
        username,
        settings=StreamerSettings(watch_streak=False, chat=ChatPresence.NEVER),
        from_category=True,
        discovery_category_slugs={"rust"},
    )


def _followed(username):
    streamer = Streamer(username, from_followers=True)
    streamer.settings = StreamerSettings(watch_streak=True, chat=ChatPresence.NEVER)
    return streamer


def test_turning_followers_on_loads_the_followed_channels():
    twitch = _followers_twitch()
    listed = _explicit("listed")
    found = _category("found")
    miner = _miner(twitch, [listed, found])

    miner.refresh_followers({"followers": True, "blacklist": ["Banned"]})

    assert twitch.follower_requests == [FollowersOrder.ASC]
    assert _names(miner) == ["listed", "found", "alpha", "beta"]
    assert miner.followers_enabled is True
    assert miner.followed_usernames == frozenset({"alpha", "beta", "listed", "found"})
    # A followed channel in STREAMERS stays a configured one, as startup
    # builds it; a category channel is now followed too.
    assert listed.from_followers is False
    assert found.from_followers is True
    added = miner.streamers[2:]
    assert all(streamer.from_followers is True for streamer in added)
    assert all(streamer.explicitly_configured is False for streamer in added)
    assert all(streamer.settings.watch_streak is True for streamer in added)
    # Loaded like startup loads them: subscribed and with a points baseline.
    subscribed = {str(topic) for topic in miner.ws_pool.topics}
    assert {
        "video-playback-by-id.id-alpha",
        "video-playback-by-id.id-beta",
    } <= subscribed
    assert len(miner.original_streamers) == len(miner.streamers)


def test_turning_followers_off_retires_the_channels_only_followers_loaded():
    twitch = _followers_twitch()
    alpha = _followed("alpha")
    found = _followed("found")
    found.from_category = True
    listed = _explicit("listed")
    listed.from_followers = True
    miner = _miner(twitch, [alpha, found, listed], followers=True)

    miner.refresh_followers({"followers": False})

    assert twitch.follower_requests == []
    assert _names(miner) == ["found", "listed"]
    assert miner.original_streamers == [101, 102]
    assert miner.ws_pool.removed == ["alpha"]
    assert miner.followed_usernames == frozenset()
    assert miner.followers_enabled is False
    # Kept by its other source, which startup builds without a streak.
    assert found.from_followers is False
    assert found.settings.watch_streak is False
    assert listed.from_followers is False
    assert listed.settings.watch_streak is True


@pytest.mark.parametrize("setting", [False, True])
def test_followers_watch_streak_applies_without_reloading_followers(setting):
    twitch = _followers_twitch()
    alpha = _followed("alpha")
    alpha.settings.watch_streak = not setting
    listed = _explicit("listed")
    listed.from_followers = True
    shared = listed.settings
    miner = _miner(twitch, [alpha, listed], followers=True)
    Settings.streamer_settings.watch_streak = True

    miner.refresh_followers({"followers": True, "followers_watch_streak": setting})

    # The switch didn't change, so the followed channels aren't asked for
    # again: a failed request would return none.
    assert twitch.follower_requests == []
    assert _names(miner) == ["alpha", "listed"]
    assert miner.followers_watch_streak is setting
    assert alpha.settings.watch_streak is setting
    # Configured channels keep their own setting.
    assert listed.settings is shared
    assert listed.settings.watch_streak is True


def test_followers_reload_matches_startup_watch_streaks_from_the_list():
    # With no followers_watch_streak, a list that leaves FOLLOWERS out keeps
    # the streaks off, as startup does.
    twitch = _followers_twitch(followed=("alpha",))
    miner = _miner(twitch)
    miner.configured_source_priority = [StreamerSource.STREAMERS]

    miner.refresh_followers({"followers": True})

    assert miner.streamers[0].settings.watch_streak is False


def test_a_watch_streak_change_copies_shared_settings():
    # A followed channel kept after leaving STREAMERS can share its
    # StreamerSettings with entries still there.
    twitch = _followers_twitch()
    shared = StreamerSettings(watch_streak=True, chat=ChatPresence.NEVER)
    kept = Streamer("kept", settings=shared, from_followers=True)
    listed = Streamer("listed", settings=shared)
    listed.explicitly_configured = True
    miner = _miner(twitch, [kept, listed], followers=True)

    miner.refresh_followers({"followers": True, "followers_watch_streak": False})

    assert kept.settings.watch_streak is False
    assert listed.settings is shared
    assert shared.watch_streak is True


def test_removed_streamer_kept_for_drops_gets_the_discovered_watch_streak():
    twitch = _followers_twitch()
    both = _explicit("both")
    both.from_category = True
    miner = _miner(twitch, [both])

    miner.remove_streamers(["both"])

    assert _names(miner) == ["both"]
    assert both.explicitly_configured is False
    assert both.settings.watch_streak is False


@pytest.mark.parametrize(
    "configured, streak",
    [
        ("kept", True),
        (Streamer("kept", settings=StreamerSettings(watch_streak=False)), False),
        (Streamer("kept", settings=StreamerSettings(watch_streak=None)), True),
    ],
)
def test_a_channel_listed_again_gets_its_configured_watch_streak(configured, streak):
    # Explicit streamers turned off left the followed channel loaded with
    # the Followers streak (off here); turned back on, STREAMERS decides
    # its streak again, as startup would.
    twitch = _followers_twitch()
    kept = _followed("kept")
    kept.settings.watch_streak = not streak
    shared = kept.settings
    miner = _miner(twitch, [kept], followers=True, watch_streak=False)
    Settings.streamer_settings.watch_streak = True

    miner.add_streamers([configured])

    assert _names(miner) == ["kept"]
    assert kept.explicitly_configured is True
    assert kept.settings.watch_streak is streak
    assert shared.watch_streak is (not streak)


def test_a_channel_leaving_streamers_with_streak_one_gets_the_followers_streak():
    # watch_streak=1 isn't on (the streak checks read `is True`); kept as a
    # followed channel, it gets the Followers streak, as startup builds it.
    twitch = _followers_twitch()
    listed = Streamer("kept", settings=StreamerSettings(watch_streak=1))
    listed.explicitly_configured = True
    miner = _miner(twitch, [listed], followers=True)
    miner.followed_usernames = frozenset({"kept"})
    Settings.streamer_settings.watch_streak = True

    miner.remove_streamers(["kept"])

    assert listed.from_followers is True
    assert listed.settings.watch_streak is True


def test_a_followed_channel_listed_with_streak_one_gets_that_setting():
    twitch = _followers_twitch()
    kept = _followed("kept")
    miner = _miner(twitch, [kept], followers=True)

    miner.add_streamers([Streamer("kept", settings=StreamerSettings(watch_streak=1))])

    assert kept.explicitly_configured is True
    assert kept.settings.watch_streak == 1
    assert kept.settings.watch_streak is not True


def _badge_miner(enabled, catalog=True):
    twitch = BadgeTwitch()
    miner = _miner(twitch)
    miner.drop_badge_catalog = FakeCatalog() if catalog else None
    miner.auto_mine_badge_drops = enabled
    miner.badge_inventory_state = None
    miner.badge_drop_streamer_limit = 2
    miner.badge_drop_category_chat = ChatPresence.NEVER
    miner.badge_drop_category_sort = "VIEWERS_DESC"
    miner.badge_drop_blacklist = set()
    return miner


def _badge(username, **flags):
    return Streamer(
        username,
        settings=StreamerSettings(watch_streak=False, chat=ChatPresence.NEVER),
        from_category=True,
        from_badge_campaign=True,
        discovery_category_slugs={"all-channel-game"},
        **flags,
    )


def test_turning_badges_off_retires_the_badge_channels():
    miner = _badge_miner(True)
    only = _badge("only")
    followed = _badge("followed", from_followers=True)
    miner.streamers[:] = [only, followed]
    miner.original_streamers[:] = [1, 2]

    miner.refresh_badge_drops({"auto_mine_badge_drops": False})

    assert miner.auto_mine_badge_drops is False
    assert _names(miner) == ["followed"]
    assert miner.original_streamers == [2]
    assert miner.ws_pool.removed == ["only"]
    assert followed.from_badge_campaign is False
    assert followed.from_category is False


def test_turning_badges_on_checks_for_badge_drops_now():
    miner = _badge_miner(False)

    miner.refresh_badge_drops({"auto_mine_badge_drops": True})
    miner.badge_check_thread.join(timeout=5)

    assert miner.auto_mine_badge_drops is True
    assert not miner.badge_check_thread.is_alive()
    assert _names(miner) == ["allchannel", "blacklisted", "allowedchannel"]


def test_a_badge_check_can_be_asked_for_while_badges_stay_on():
    miner = _badge_miner(True)

    miner.refresh_badge_drops({"auto_mine_badge_drops": True})
    assert getattr(miner, "badge_check_thread", None) is None

    miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
    miner.badge_check_thread.join(timeout=5)

    assert _names(miner) == ["allchannel", "blacklisted", "allowedchannel"]


def test_no_badge_check_is_asked_for_while_badges_are_off():
    miner = _badge_miner(False)

    miner.refresh_badge_drops({"auto_mine_badge_drops": False}, check=True)

    assert getattr(miner, "badge_check_thread", None) is None
    assert miner.streamers == []


def test_turning_badges_on_without_the_catalog_checks_nothing():
    miner = _badge_miner(False, catalog=False)

    miner.refresh_badge_drops({"auto_mine_badge_drops": True})

    assert miner.auto_mine_badge_drops is True
    assert getattr(miner, "badge_check_thread", None) is None
    assert miner.streamers == []


def test_a_badge_check_running_when_badges_turn_off_adds_nothing():
    # The check looks for channels without the lock; a reload that turns
    # Badge campaigns off meanwhile retires them, and the check must not add
    # what it found afterwards.
    miner = _badge_miner(True)
    lookup = miner.twitch.get_live_streamers_for_category

    def turned_off_meanwhile(selector, **kwargs):
        miner.refresh_badge_drops({"auto_mine_badge_drops": False})
        return lookup(selector, **kwargs)

    miner.twitch.get_live_streamers_for_category = turned_off_meanwhile

    miner._TwitchChannelPointsMiner__run_badge_check()

    assert miner.auto_mine_badge_drops is False
    assert miner.streamers == []


def test_a_badge_check_that_waited_skips_a_stopped_miner():
    # Shutdown retired the chats; a check still waiting for the lock must not
    # add channels (and chats) after it.
    miner = _badge_miner(True)
    miner.badge_check_lock = threading.Lock()
    miner.badge_check_lock.acquire()
    miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
    miner.running = False

    miner.badge_check_lock.release()
    miner.badge_check_thread.join(timeout=5)

    assert miner.streamers == []
    assert miner.ws_pool.topics == []


def test_a_badge_check_running_when_the_miner_stops_adds_nothing():
    miner = _badge_miner(True)
    lookup = miner.twitch.get_live_streamers_for_category

    def stopped_meanwhile(selector, **kwargs):
        miner.running = False
        return lookup(selector, **kwargs)

    miner.twitch.get_live_streamers_for_category = stopped_meanwhile

    miner._TwitchChannelPointsMiner__run_badge_check()

    assert miner.streamers == []
    assert miner.ws_pool.topics == []


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_badge_check_adds_nothing_once_shutdown_began(when):
    # Shutdown sets workers_stopping before it retires the chats and clears
    # running, so a check that looks or waits meanwhile must not add
    # channels it would miss.
    miner = _badge_miner(True)
    miner.workers_stopping = threading.Event()
    if when == "before":
        miner.workers_stopping.set()
    else:
        lookup = miner.twitch.get_live_streamers_for_category

        def shutdown_began(selector, **kwargs):
            miner.workers_stopping.set()
            return lookup(selector, **kwargs)

        miner.twitch.get_live_streamers_for_category = shutdown_began

    miner._TwitchChannelPointsMiner__run_badge_check()

    assert miner.running is True
    assert miner.streamers == []
    assert miner.ws_pool.topics == []


def test_shutdown_retires_the_chat_of_a_channel_a_badge_check_is_adding():
    # The check holds config_reload_lock while it adds a channel; shutdown
    # takes its snapshot under the lock, so the channel is in it and its
    # chat is retired with the others.
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.streamers = []
    miner.running = True
    miner.twitch = SimpleNamespace(running=True)
    miner.ws_pool = None
    miner.minute_watcher_thread = None
    miner.sync_campaigns_thread = None
    miner.drop_badge_catalog_thread = None
    miner.drop_badge_catalog_stop_event = threading.Event()
    miner.workers_stopping = threading.Event()
    miner.config_reload_lock = threading.RLock()
    added = Streamer(
        "badge-channel",
        settings=StreamerSettings(chat=ChatPresence.ALWAYS),
        from_category=True,
        from_badge_campaign=True,
    )
    added.irc_chat = FakeIrcChat()
    adding = threading.Event()
    stop_started = threading.Event()

    def badge_check():
        with miner.config_reload_lock:
            adding.set()
            assert stop_started.wait(5)
            # Shutdown is waiting for the lock now; the check adds its find.
            miner.streamers.append(added)

    check = threading.Thread(target=badge_check)
    check.start()
    assert adding.wait(5)
    miner.workers_stopping.set()

    def save_state(retire_all=False):
        stop_started.set()

    with (
        patch.object(
            TwitchChannelPointsMiner, "_TwitchChannelPointsMiner__stop_history_journal"
        ),
        patch.object(
            TwitchChannelPointsMiner,
            "_TwitchChannelPointsMiner__save_daily_report_state_safely",
            side_effect=save_state,
        ),
    ):
        miner._TwitchChannelPointsMiner__stop_workers_now()
    check.join(5)

    assert added.irc_chat.stopped is True
    assert miner.running is False


def test_badge_checks_run_one_at_a_time():
    miner = _badge_miner(True)
    miner.badge_check_lock = threading.Lock()
    miner.badge_check_lock.acquire()
    miner.refresh_badge_drops({"auto_mine_badge_drops": False})
    miner.refresh_badge_drops({"auto_mine_badge_drops": True})

    # The started check waits for the one holding the lock.
    miner.badge_check_thread.join(timeout=0.2)
    assert miner.badge_check_thread.is_alive()
    assert miner.streamers == []

    miner.badge_check_lock.release()
    miner.badge_check_thread.join(timeout=5)
    assert _names(miner) == ["allchannel", "blacklisted", "allowedchannel"]


def test_a_badge_check_that_waited_sees_badges_turned_off():
    miner = _badge_miner(True)
    miner.badge_check_lock = threading.Lock()
    miner.badge_check_lock.acquire()
    miner.refresh_badge_drops({"auto_mine_badge_drops": False})
    miner.refresh_badge_drops({"auto_mine_badge_drops": True})
    miner.refresh_badge_drops({"auto_mine_badge_drops": False})

    miner.badge_check_lock.release()
    miner.badge_check_thread.join(timeout=5)

    assert miner.streamers == []


def _switching_twitch():
    twitch = FakeTwitch(eligible_categories=["game"], wildcard_categories=["game"])
    lookup = twitch.filter_categories_with_active_drops
    # Only the categories asked about can have an active campaign.
    twitch.filter_categories_with_active_drops = lambda categories, **kwargs: [
        category for category in lookup(categories, **kwargs) if category in categories
    ]
    return twitch


def test_turning_categories_off_hands_a_channel_wildcard_finds_to_wildcard():
    # Categories off, Wildcard on: wildcard discovery finds the channel the
    # Categories source loaded. It stays loaded, now as a wildcard channel,
    # as startup with these settings would load it.
    miner = _miner(_switching_twitch())
    miner.refresh_categories({"categories": ["game"]})
    (streamer,) = miner.streamers
    assert streamer.from_wildcard_category is False

    miner.refresh_categories(
        {
            "categories": ["game"],
            "categories_enabled": False,
            "wildcard_categories": True,
        }
    )

    assert miner.streamers == [streamer]
    assert miner.ws_pool.removed == []
    assert streamer.from_category is True
    assert streamer.from_wildcard_category is True
    assert streamer.discovery_category_slugs == {"game"}


def test_turning_wildcard_off_hands_a_channel_categories_finds_to_categories():
    miner = _miner(_switching_twitch())
    miner.refresh_categories({"categories": [], "wildcard_categories": True})
    (streamer,) = miner.streamers
    assert streamer.from_wildcard_category is True

    miner.refresh_categories({"categories": ["game"], "wildcard_categories": False})

    assert miner.streamers == [streamer]
    assert miner.ws_pool.removed == []
    assert streamer.from_category is True
    assert streamer.from_wildcard_category is False


def test_a_badge_channel_is_left_to_the_badge_checks():
    miner = _miner(_switching_twitch())
    badge = Streamer(
        "game-streamer",
        settings=StreamerSettings(watch_streak=False, chat=ChatPresence.NEVER),
        from_category=True,
        from_badge_campaign=True,
        discovery_category_slugs={"badge-game"},
    )
    miner.streamers[:] = [badge]
    miner.original_streamers[:] = [1]

    miner.refresh_categories({"categories": ["game"]})

    assert miner.streamers == [badge]
    assert badge.from_badge_campaign is True
    assert badge.discovery_category_slugs == {"badge-game"}


# --- Review fixes: a failed follow list, loads without the lock, chats
# stopped after the lock, every badge check joined at shutdown.


def _free_elsewhere(lock):
    """Whether another thread can take `lock` right now."""
    result = []

    def probe():
        took = lock.acquire(blocking=False)
        result.append(took)
        if took:
            lock.release()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    return result == [True]


class _LockProbeChat(FakeIrcChat):
    """A live chat that notes whether config_reload_lock was free when it was
    stopped."""

    def __init__(self, lock):
        super().__init__()
        self.lock = lock
        self.stops = 0
        self.lock_free = None
        self.alive = True
        # Still running after a join returns, as a chat that outlives the
        # bounded join.
        self.stays_alive = False

    def is_alive(self):
        return self.alive

    def stop(self):
        self.stops += 1
        self.lock_free = _free_elsewhere(self.lock)
        super().stop()

    def join(self, timeout=None):
        super().join(timeout)
        if not self.stays_alive:
            self.alive = False


def test_a_failed_follow_list_leaves_followers_off_until_a_later_reload(caplog):
    twitch = _followers_twitch()
    answers = [None, ["alpha", "found"]]

    def get_followers(order=None, none_on_error=False):
        # Told apart from an empty follow list.
        assert none_on_error is True
        twitch.follower_requests.append(order)
        return answers.pop(0)

    twitch.get_followers = get_followers
    found = _category("found")
    miner = _miner(twitch, [found])

    applied = miner.refresh_followers(
        {"followers": True, "followers_watch_streak": False}
    )

    assert applied is False
    assert miner.followers_enabled is False
    assert miner.followed_usernames == frozenset()
    assert _names(miner) == ["found"]
    assert found.from_followers is False
    assert miner.ws_pool.topics == []
    # The watch streak setting still applies.
    assert miner.followers_watch_streak is False
    assert "Followers stays off" in caplog.text

    # The next reload sees Followers still off and asks again.
    assert miner.refresh_followers({"followers": True}) is True

    assert twitch.follower_requests == [FollowersOrder.ASC, FollowersOrder.ASC]
    assert miner.followers_enabled is True
    assert _names(miner) == ["found", "alpha"]
    assert found.from_followers is True
    assert "video-playback-by-id.id-alpha" in {
        str(topic) for topic in miner.ws_pool.topics
    }


def test_followed_channels_are_loaded_without_the_reload_lock():
    twitch = _followers_twitch(("alpha", "beta"))
    miner = _miner(twitch)
    lock = miner.config_reload_lock
    calls = []

    def tracked(streamer):
        return any(item is streamer for item in miner.streamers)

    def get_channel_id(username):
        calls.append(("id", username, _free_elsewhere(lock)))
        return f"id-{username}"

    def load_channel_points_context(streamer, claim=True):
        calls.append(
            (
                "points",
                streamer.username,
                claim,
                tracked(streamer),
                _free_elsewhere(lock),
            )
        )

    def check_streamer_online(streamer):
        calls.append(
            ("online", streamer.username, tracked(streamer), _free_elsewhere(lock))
        )
        streamer.is_online = True

    twitch.get_channel_id = get_channel_id
    twitch.load_channel_points_context = load_channel_points_context
    twitch.check_streamer_online = check_streamer_online

    miner.refresh_followers({"followers": True})

    assert _names(miner) == ["alpha", "beta"]
    assert calls == [
        # Built: no bonus claim and no online check before it is tracked.
        ("id", "alpha", True),
        ("points", "alpha", False, False, True),
        ("id", "beta", True),
        ("points", "beta", False, False, True),
        # Then loaded as startup loads it, once tracked.
        ("points", "alpha", True, True, True),
        ("online", "alpha", True, True),
        ("points", "beta", True, True, True),
        ("online", "beta", True, True),
    ]


def test_shutdown_during_the_follow_load_stops_building():
    twitch = _followers_twitch(("alpha", "beta", "gamma"))
    miner = _miner(twitch)
    miner.workers_stopping = threading.Event()
    asked = []
    online = []

    def get_channel_id(username):
        asked.append(username)
        # Shutdown begins while the first channel loads.
        miner.workers_stopping.set()
        return f"id-{username}"

    twitch.get_channel_id = get_channel_id
    twitch.check_streamer_online = lambda streamer: online.append(streamer.username)

    miner.refresh_followers({"followers": True})

    assert asked == ["alpha"]
    assert miner.streamers == []
    assert miner.original_streamers == []
    assert miner.ws_pool.topics == []
    assert online == []


@pytest.mark.parametrize("change", ["off", "off-and-on"])
def test_a_follow_load_another_reload_overtook_tracks_nothing(change):
    twitch = _followers_twitch(("alpha", "beta"))
    miner = _miner(twitch)
    # Reentrant, as in the miner: the reload below runs on this thread.
    miner.config_reload_lock = threading.RLock()
    online = []
    points = []
    twitch.check_streamer_online = lambda streamer: online.append(streamer.username)
    twitch.load_channel_points_context = lambda streamer, claim=True: points.append(
        (streamer.username, claim)
    )

    def get_channel_id(username):
        if username == "beta":
            if change == "off":
                miner.refresh_followers({"followers": False})
            else:
                # Turned off and on again by reloads since, which load
                # their own channels.
                miner.followers_generation += 2
        return f"id-{username}"

    twitch.get_channel_id = get_channel_id

    miner.refresh_followers({"followers": True})

    assert miner.streamers == []
    assert miner.original_streamers == []
    # The channels built are dropped with nothing left behind: no topics,
    # no online check (which joins the chat and writes History) and no
    # bonus claim.
    assert miner.ws_pool.topics == []
    assert online == []
    assert points == [("alpha", False), ("beta", False)]


def test_a_channel_another_source_tracked_during_the_follow_load_is_kept():
    twitch = _followers_twitch(("alpha",))
    miner = _miner(twitch)
    # Reentrant, as in the miner: the category refresh below runs on this
    # thread.
    miner.config_reload_lock = threading.RLock()
    found = _category("alpha")

    def get_channel_id(username):
        with miner.config_reload_lock:
            miner.streamers.append(found)
            miner.original_streamers.append(7)
        return f"id-{username}"

    twitch.get_channel_id = get_channel_id

    miner.refresh_followers({"followers": True})

    assert miner.streamers == [found]
    assert miner.original_streamers == [7]
    assert found.from_followers is True
    assert miner.ws_pool.topics == []


def _with_probe_chat(streamer, lock):
    streamer.settings.chat = ChatPresence.ALWAYS
    streamer.irc_chat = _LockProbeChat(lock)
    return streamer.irc_chat


def test_turning_followers_off_stops_chats_after_the_reload_lock():
    miner = _miner(_followers_twitch(), followers=True)
    alpha = _followed("alpha")
    chat = _with_probe_chat(alpha, miner.config_reload_lock)
    miner.streamers[:] = [alpha]
    miner.original_streamers[:] = [1]

    miner.refresh_followers({"followers": False})

    assert miner.streamers == []
    assert chat.retired is True
    assert chat.stops == 1
    assert chat.lock_free is True
    assert miner.chats_to_retire == []


def test_turning_badges_off_stops_chats_after_the_reload_lock():
    miner = _badge_miner(True)
    only = _badge("only")
    chat = _with_probe_chat(only, miner.config_reload_lock)
    miner.streamers[:] = [only]
    miner.original_streamers[:] = [1]

    miner.refresh_badge_drops({"auto_mine_badge_drops": False})

    assert miner.streamers == []
    assert chat.stops == 1
    assert chat.lock_free is True


def test_a_badge_check_stops_stale_chats_after_the_reload_lock():
    miner = _badge_miner(True)
    stale = _badge("stale")
    chat = _with_probe_chat(stale, miner.config_reload_lock)
    miner.streamers[:] = [stale]
    miner.original_streamers[:] = [1]

    miner._TwitchChannelPointsMiner__run_badge_check()

    assert "stale" not in _names(miner)
    assert chat.stops == 1
    assert chat.lock_free is True


def test_removing_a_streamer_stops_its_chat_after_the_reload_lock():
    miner = _miner(_followers_twitch())
    listed = _explicit("listed")
    chat = _with_probe_chat(listed, miner.config_reload_lock)
    miner.streamers[:] = [listed]
    miner.original_streamers[:] = [1]

    miner.remove_streamers(["listed"])

    assert miner.streamers == []
    assert chat.stops == 1
    assert chat.lock_free is True


def test_a_category_refresh_stops_stale_chats_after_the_reload_lock():
    miner = _miner(_switching_twitch())
    stale = _category("stale")
    chat = _with_probe_chat(stale, miner.config_reload_lock)
    miner.streamers[:] = [stale]
    miner.original_streamers[:] = [1]

    miner.refresh_categories({"categories": ["game"]})

    assert "stale" not in _names(miner)
    assert chat.stops == 1
    assert chat.lock_free is True


def test_a_chat_shutdown_stopped_is_left_to_shutdown():
    # The chat is marked retired and queued under the lock; once shutdown
    # has stopped it and dropped it from the queue, the reload skips it.
    miner = _miner(_followers_twitch())
    alpha = _followed("alpha")
    chat = _with_probe_chat(alpha, threading.Lock())

    with miner_module._config_reload_locked(miner):
        miner_module._retire_chat_after_unlock(miner, alpha)
        assert chat.retired is True
        assert chat.stops == 0
        assert miner.chats_to_retire == [chat]
        miner_module._finish_chat_retirement(miner, chat)

    assert chat.stops == 0
    assert miner.chats_to_retire == []


class _BlockingJoinChat(_LockProbeChat):
    """A chat whose first join (the reload's) waits until the test releases
    it; later joins return at once, as for a thread that has ended."""

    def __init__(self, lock):
        super().__init__(lock)
        self.joins = 0
        self.joining = threading.Event()
        self.release = threading.Event()

    def join(self, timeout=None):
        self.joins += 1
        if self.joins == 1:
            self.joining.set()
            assert self.release.wait(5)
        super().join(timeout)


def _retiring_reload(miner, streamers):
    """A reload thread that retires `streamers` under config_reload_lock and
    stops their chats once it is released."""

    def retire():
        with miner_module._config_reload_locked(miner):
            for streamer in streamers:
                miner_module._retire_chat_after_unlock(miner, streamer)

    return threading.Thread(target=retire, daemon=True)


def _stopping_miner():
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.streamers = []
    miner.running = True
    miner.twitch = SimpleNamespace(running=True)
    miner.ws_pool = None
    miner.minute_watcher_thread = None
    miner.sync_campaigns_thread = None
    miner.drop_badge_catalog_thread = None
    miner.drop_badge_catalog_stop_event = threading.Event()
    miner.workers_stopping = threading.Event()
    miner.config_reload_lock = threading.RLock()
    return miner


def _stop_workers(miner):
    with (
        patch.object(
            TwitchChannelPointsMiner, "_TwitchChannelPointsMiner__stop_history_journal"
        ),
        patch.object(
            TwitchChannelPointsMiner,
            "_TwitchChannelPointsMiner__save_daily_report_state_safely",
        ),
    ):
        miner._TwitchChannelPointsMiner__stop_workers_now()


def test_shutdown_stops_the_chats_a_reload_has_not_stopped_yet():
    miner = _stopping_miner()
    retired = _followed("alpha")
    chat = _with_probe_chat(retired, miner.config_reload_lock)
    miner.chats_to_retire = [retired.mark_chat_retired()]

    _stop_workers(miner)

    assert chat.stops == 1
    assert chat.retired is True
    assert miner.chats_to_retire == []


def test_a_chat_still_running_after_the_reload_join_is_left_for_shutdown():
    # The reload's bounded join returns with the chat still running: it
    # stays queued, and shutdown stops it and waits for it again.
    miner = _stopping_miner()
    alpha = _followed("alpha")
    chat = _with_probe_chat(alpha, miner.config_reload_lock)
    chat.stays_alive = True

    with miner_module._config_reload_locked(miner):
        miner_module._retire_chat_after_unlock(miner, alpha)

    assert chat.stops == 1
    assert chat.lock_free is True
    assert miner.chats_to_retire == [chat]

    chat.stays_alive = False
    _stop_workers(miner)

    assert chat.stops == 2
    assert chat.alive is False
    assert miner.chats_to_retire == []


def test_a_chat_whose_stop_fails_is_left_for_shutdown():
    miner = _stopping_miner()
    alpha = _followed("alpha")
    chat = _with_probe_chat(alpha, miner.config_reload_lock)
    failures = [RuntimeError("socket gone")]
    stop = chat.stop

    def failing_stop():
        if failures:
            raise failures.pop()
        stop()

    chat.stop = failing_stop

    with miner_module._config_reload_locked(miner):
        miner_module._retire_chat_after_unlock(miner, alpha)

    assert chat.alive is True
    assert miner.chats_to_retire == [chat]

    _stop_workers(miner)

    assert chat.stops == 1
    assert chat.alive is False
    assert miner.chats_to_retire == []


def test_shutdown_stops_the_chats_of_a_reload_still_stopping_one():
    # The reload's first chat takes long to stop. Shutdown still sees it and
    # the chat queued after it, and stops both itself.
    miner = _stopping_miner()
    alpha = _followed("alpha")
    alpha.settings.chat = ChatPresence.ALWAYS
    first = alpha.irc_chat = _BlockingJoinChat(miner.config_reload_lock)
    beta = _followed("beta")
    second = _with_probe_chat(beta, miner.config_reload_lock)
    reload = _retiring_reload(miner, [alpha, beta])

    reload.start()
    try:
        assert first.joining.wait(5)
        assert miner.chats_to_retire == [first, second]

        _stop_workers(miner)

        assert second.retired is True
        assert second.stops == 1
        assert second.lock_free is True
        # Stopped again and waited for by shutdown too.
        assert first.stops == 2
        assert first.joins == 2
        assert miner.chats_to_retire == []
    finally:
        first.release.set()
        reload.join(timeout=5)
    assert not reload.is_alive()
    # The reload leaves the chat shutdown stopped alone.
    assert second.stops == 1
    assert miner.chats_to_retire == []


def test_a_category_fallback_after_shutdown_began_adds_nothing():
    # Followers off: the reload's deferred chat stop blocks, shutdown begins,
    # and then the watcher's category fallback runs. Shutdown already took
    # its snapshot, so the refresh must add no channel (with a chat and
    # topics shutdown would never retire).
    miner = _miner(_switching_twitch(), followers=True)
    miner.config_reload_lock = threading.RLock()
    miner.workers_stopping = threading.Event()
    alpha = _followed("alpha")
    alpha.settings.chat = ChatPresence.ALWAYS
    first = alpha.irc_chat = _BlockingJoinChat(miner.config_reload_lock)
    miner.streamers[:] = [alpha]
    miner.original_streamers[:] = [1]
    reload = threading.Thread(
        target=miner.refresh_followers, args=({"followers": False},), daemon=True
    )

    reload.start()
    try:
        assert first.joining.wait(5)
        assert miner.streamers == []
        miner.workers_stopping.set()
        topics = list(miner.ws_pool.topics)

        miner.refresh_categories({"categories": ["game"]})

        assert miner.streamers == []
        assert miner.ws_pool.topics == topics
    finally:
        first.release.set()
        reload.join(timeout=5)
    assert not reload.is_alive()
    assert miner.streamers == []


def test_a_scheduled_category_refresh_after_shutdown_began_adds_nothing():
    miner = _miner(_switching_twitch())
    miner.workers_stopping = threading.Event()
    miner.categories_enabled = True
    miner.wildcard_categories = True
    miner.wildcard_category_limit = 10
    miner.wildcard_category_streamer_limit = 1
    miner.wildcard_category_pin_active = True
    miner.workers_stopping.set()

    miner._TwitchChannelPointsMiner__refresh_scheduled_categories(
        ["game"],
        blacklist=[],
        drops_enabled=True,
        limit=30,
        sort_by="VIEWERS_DESC",
        campaign_order="ORDER",
        category_chat=ChatPresence.NEVER,
        category_log_level=20,
    )

    assert miner.streamers == []
    assert miner.twitch.filter_calls == []


def test_adding_streamers_after_shutdown_began_adds_nothing():
    miner = _miner(_followers_twitch())
    miner.workers_stopping = threading.Event()
    miner.workers_stopping.set()

    miner.add_streamers(["listed"])

    assert miner.streamers == []
    assert miner.ws_pool.topics == []


def test_a_streamer_added_back_keeps_its_new_chat_from_an_old_retirement():
    # The reload queued beta's chat; beta is added back (a new chat) before
    # the reload gets to stopping it. The old chat stops, the new one is
    # neither retired nor stopped.
    miner = _miner(_followers_twitch())
    miner.config_reload_lock = threading.RLock()
    alpha = _followed("alpha")
    alpha.settings.chat = ChatPresence.ALWAYS
    first = alpha.irc_chat = _BlockingJoinChat(miner.config_reload_lock)
    beta = _followed("beta")
    old_chat = _with_probe_chat(beta, miner.config_reload_lock)
    reload = _retiring_reload(miner, [alpha, beta])

    reload.start()
    try:
        assert first.joining.wait(5)
        assert old_chat.retired is True

        miner.add_streamers([beta])

        new_chat = beta.irc_chat
        assert new_chat is not old_chat
        assert new_chat.retired is False
    finally:
        first.release.set()
        reload.join(timeout=5)
    assert not reload.is_alive()
    assert old_chat.stops == 1
    assert beta.irc_chat is new_chat
    assert new_chat.retired is False
    assert new_chat._stop_event.is_set() is False
    assert miner.chats_to_retire == []


def test_badge_checks_started_back_to_back_are_all_kept():
    miner = _badge_miner(True)
    miner.badge_check_lock = threading.Lock()
    miner.badge_check_lock.acquire()
    try:
        miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
        first = miner.badge_check_thread
        miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
        second = miner.badge_check_thread
        assert first is not second
        assert miner.badge_check_threads == [first, second]
    finally:
        miner.badge_check_lock.release()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive() and not second.is_alive()

    # Finished checks are dropped when the next one starts.
    miner.refresh_badge_drops({"auto_mine_badge_drops": True}, check=True)
    miner.badge_check_thread.join(timeout=5)
    assert miner.badge_check_threads == [miner.badge_check_thread]


class _FakeCheckThread:
    def __init__(self, joins):
        self.joins = joins

    def is_alive(self):
        return True

    def join(self, timeout=None):
        self.joins.append((self, timeout))


def test_shutdown_waits_for_every_badge_check():
    miner = _stopping_miner()
    joins = []
    first = _FakeCheckThread(joins)
    second = _FakeCheckThread(joins)
    miner.badge_check_threads = [first, second]
    miner.badge_check_thread = second

    _stop_workers(miner)

    assert [thread for thread, _ in joins] == [first, second]
    # One deadline for all of them.
    assert all(0 <= timeout <= 30 for _, timeout in joins)
    assert joins[1][1] <= joins[0][1]


def test_blacklisting_retires_a_channel_whatever_loaded_it():
    twitch = _followers_twitch()
    listed = _explicit("listed")
    found = _category("found")
    alpha = _followed("alpha")
    badge = _badge("badge")
    kept = _explicit("kept")
    miner = _miner(twitch, [listed, found, alpha, badge, kept], followers=True)
    miner.badge_drop_blacklist = set()

    miner.apply_blacklist(["Listed", " found ", "alpha", "badge", ""])

    assert _names(miner) == ["kept"]
    assert miner.original_streamers == [104]
    assert miner.ws_pool.removed == ["listed", "found", "alpha", "badge"]
    # Discovery reads the new list from now on.
    assert miner.badge_drop_blacklist == {"listed", "found", "alpha", "badge"}
    assert miner.followed_usernames == frozenset()


def test_an_unchanged_blacklist_retires_nothing():
    twitch = _followers_twitch()
    miner = _miner(twitch, [_explicit("listed")])
    miner.badge_drop_blacklist = {"old"}

    miner.apply_blacklist([])

    assert _names(miner) == ["listed"]
    assert miner.ws_pool.removed == []
    assert miner.badge_drop_blacklist == set()


def test_a_followed_channel_that_left_the_blacklist_is_loaded_again():
    twitch = _followers_twitch()
    alpha = _followed("alpha")
    found = _category("found")
    miner = _miner(twitch, [alpha, found], followers=True)

    miner.refresh_followers(
        {"followers": True, "blacklist": ["banned", "listed"]}, reload=True
    )

    assert twitch.follower_requests == [FollowersOrder.ASC]
    assert _names(miner) == ["alpha", "found", "beta"]
    assert miner.followed_usernames == frozenset({"alpha", "beta", "found"})
    # Tracked by a category, now followed too, as startup would build it.
    assert found.from_followers is True
    assert miner.streamers[2].from_followers is True


def test_a_follow_list_reload_while_followers_is_off_loads_nothing():
    twitch = _followers_twitch()
    miner = _miner(twitch, [_category("found")])

    miner.refresh_followers({"followers": False, "blacklist": []}, reload=True)

    assert twitch.follower_requests == []
    assert _names(miner) == ["found"]


def test_a_failed_follow_list_reload_keeps_followers_on(caplog):
    twitch = _followers_twitch()
    twitch.get_followers = lambda order=None, none_on_error=False: None
    alpha = _followed("alpha")
    miner = _miner(twitch, [alpha], followers=True)

    with caplog.at_level("WARNING"):
        applied = miner.refresh_followers(
            {"followers": True, "blacklist": []}, reload=True
        )

    # False: the config watcher tries again at the next reload.
    assert applied is False
    assert miner.followers_enabled is True
    assert _names(miner) == ["alpha"]
    assert miner.followed_usernames == frozenset({"alpha"})
    assert "after the blacklist changed" in caplog.text


def test_the_shared_blacklist_changes_under_the_retirement_lock(monkeypatch):
    # A scheduled category refresh waiting for the lock reads the new list
    # as soon as it gets the lock, so it can't add a retired channel back.
    twitch = _followers_twitch()
    found = _category("found")
    miner = _miner(twitch, [found, _explicit("kept")])
    miner.badge_drop_blacklist = set()
    live = []
    seen = []

    def retire(streamer):
        lock = miner.config_reload_lock
        held = lock._is_owned() if hasattr(lock, "_is_owned") else lock.locked()
        seen.append((list(live), held))

    monkeypatch.setattr(miner_module.history_journal.JOURNAL, "retire", retire)

    miner.apply_blacklist(["Found"], live)

    assert seen == [(["found"], True)]
    assert live == ["found"]
    assert _names(miner) == ["kept"]


def test_a_category_refresh_after_the_blacklist_change_skips_the_channel():
    # The refresh that got the lock right after the retirement reads the new
    # list: the channel stays out.
    twitch = FakeTwitch(eligible_categories=["rust"], wildcard_categories=[])
    # The category lists the blacklisted channel, so the refresh would load
    # it back without the new list.
    twitch.get_live_streamers_for_category = lambda *args, **kwargs: ["found"]
    found = _category("found")
    miner = _miner(twitch, [found])
    miner.badge_drop_blacklist = set()
    live = []

    miner.apply_blacklist(["found"], live)
    miner.refresh_categories({"categories": ["rust"], "blacklist": live})
    assert "found" not in _names(miner)

    # Without the list, the same refresh loads it.
    live[:] = []
    miner.refresh_categories({"categories": ["rust"], "blacklist": live})
    assert "found" in _names(miner)


# --- The config watcher through a real miner, with a step failing ---------


def _raise_once(function, error=RuntimeError("Twitch is down")):
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise error
        return function(*args, **kwargs)

    return wrapped


def test_a_reverted_blacklist_comes_back_after_a_failed_apply(monkeypatch):
    # The apply publishes the list, then a retirement step raises. The next
    # save takes the name off again: the shared list, the badge blacklist
    # and the channel all come back.
    from tests.test_runner import _blacklist_config, _drive_watcher

    twitch = FakeTwitch(eligible_categories=["rust"], wildcard_categories=[])
    twitch.get_live_streamers_for_category = lambda *args, **kwargs: ["found"]
    miner = _miner(twitch, [_category("found")])
    miner.badge_drop_blacklist = set()
    miner.ws_pool.remove_streamer_topics = _raise_once(
        miner.ws_pool.remove_streamer_topics
    )
    mine = {"categories": ["rust"]}
    initial = _blacklist_config([], (), **mine)

    _drive_watcher(
        monkeypatch,
        miner,
        initial,
        [
            _blacklist_config(["found"], (), **mine),
            _blacklist_config([], (), **mine),
            _blacklist_config([], (), **mine),
        ],
    )

    assert initial.MINE_CONFIG["blacklist"] == []
    assert miner.badge_drop_blacklist == set()
    assert "found" in _names(miner)


class _TopicPool:
    """A pool that keeps each topic with the object it was submitted for,
    once, as the real one does (a topic a socket holds is skipped). Removing a streamer's topics raises once for each name in `fail_for`,
    after the topics are gone, as a websocket close that fails does."""

    def __init__(self, fail_for=()):
        self.topics = []
        self.fail_for = set(fail_for)

    def submit(self, topic):
        if topic not in self.topics:
            self.topics.append(topic)

    def remove_streamer_topics(self, streamer):
        self.topics = [topic for topic in self.topics if topic.streamer is not streamer]
        if streamer.username in self.fail_for:
            self.fail_for.discard(streamer.username)
            raise RuntimeError("offline injected websocket close failure")


def test_a_blacklist_revert_after_a_partial_retirement_rebuilds_the_channels(
    monkeypatch,
):
    # Retiring the second of two blacklisted channels raises partway. The
    # next save takes both off the list: both come back fully working, as
    # new objects, not the torn-down ones adopted as they are.
    from tests.test_runner import _blacklist_config, _drive_watcher
    from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
    from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
    from TwitchChannelPointsMiner.history import journal

    old = [_explicit("one"), _explicit("two")]
    miner = _miner(_followers_twitch(followed=()), old)
    streamers = miner.streamers = CopyOnWriteList(list(miner.streamers))
    baselines = miner.original_streamers = CopyOnWriteList(
        list(miner.original_streamers)
    )
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    pool = miner.ws_pool = _TopicPool(fail_for={"two"})
    for streamer in old:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    assert all(journal.JOURNAL.eligible(streamer) for streamer in old)
    initial = _blacklist_config([], ("one", "two"))

    _drive_watcher(
        monkeypatch,
        miner,
        initial,
        [
            _blacklist_config(["one", "two"], ("one", "two")),
            _blacklist_config([], ("one", "two")),
            _blacklist_config([], ("one", "two")),
        ],
    )

    assert initial.MINE_CONFIG["blacklist"] == []
    assert miner.badge_drop_blacklist == set()
    assert _names(miner) == ["one", "two"]
    current = list(miner.streamers)
    # The retirement finished for both, the failing step's included.
    assert not any(streamer in current for streamer in old)
    assert all(streamer.irc_chat.stopped for streamer in old)
    # The tracked objects record History and have a chat that runs.
    assert all(journal.JOURNAL.eligible(streamer) for streamer in current)
    assert all(
        streamer.irc_chat is None or not streamer.irc_chat.stopped
        for streamer in current
    )
    # Every channel subscription is bound to a tracked object, one each
    # (account topics such as user-drop-events have no streamer).
    assert all(
        any(topic.streamer is streamer for streamer in current)
        for topic in pool.topics
        if topic.streamer is not None
    )
    assert sorted(
        topic.streamer.username
        for topic in pool.topics
        if topic.topic == "video-playback-by-id"
    ) == ["one", "two"]
    # The shared lists are the same objects, with a baseline per channel.
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert len(miner.original_streamers) == len(miner.streamers)


def test_a_streamers_entry_unblocked_after_a_failed_pass_is_added_again(
    monkeypatch,
):
    # The save that blacklists "one" also adds "new", whose addition fails;
    # the next save unblocks "one": it is tracked again.
    from tests.test_runner import _blacklist_config, _drive_watcher

    miner = _miner(_followers_twitch(followed=()), [_explicit("one")])
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "add_streamers",
        _raise_once(TwitchChannelPointsMiner.add_streamers),
    )
    initial = _blacklist_config([], ("one",))

    _drive_watcher(
        monkeypatch,
        miner,
        initial,
        [
            _blacklist_config(["one"], ("one", "new")),
            _blacklist_config([], ("one",)),
            _blacklist_config([], ("one",)),
        ],
    )

    assert _names(miner) == ["one"]


def _drive_saves(monkeypatch, miner, initial, saves):
    """Run the config watcher for one pass per `(digest, config)` in
    `saves`; it stops after the last. `initial` is loaded as b"initial", so
    a save with that digest restores its exact bytes."""
    from TwitchChannelPointsMiner import runner

    tick = [0]
    initial.__loaded_digest__ = b"initial"

    def sleep(_interval):
        tick[0] += 1
        if tick[0] > len(saves):
            miner.running = False

    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(
        runner,
        "_config_digest",
        lambda _path: saves[min(tick[0], len(saves)) - 1][0],
    )
    monkeypatch.setattr(runner, "_load_config", lambda _path: saves[tick[0] - 1][1])
    runner._watch_config("config.py", miner, initial, 1)


class _RealRemovalPool(WebSocketsPool):
    """The production WebSocketsPool.remove_streamer_topics over fake,
    unopened sockets (one per topic, so removals pop and close trailing
    ones). A socket whose streamer is in `fail_for` raises on close, after
    the pool already dropped its topics. submit only files the topic, once,
    as the production one does."""

    def __init__(self, fail_for=()):
        super().__init__(
            SimpleNamespace(
                twitch_login=SimpleNamespace(
                    get_auth_token=lambda: pytest.fail("unexpected token request")
                )
            ),
            [],
            {},
        )
        self.fail_for = set(fail_for)

    def submit(self, topic):
        if topic in self.topics:
            return
        name = getattr(topic.streamer, "username", None)

        def close():
            if name in self.fail_for:
                self.fail_for.discard(name)
                raise RuntimeError("offline injected websocket close failure")

        self.ws.append(
            SimpleNamespace(
                index=len(self.ws),
                topics=[topic],
                pending_topics=[],
                is_opened=False,
                forced_close=False,
                close=close,
            )
        )

    @property
    def topics(self):
        return [topic for websocket in self.ws for topic in websocket.topics]


def _operational_miner(monkeypatch, names, fail_topics_for=(), real_pool=False):
    """A miner tracking explicit `names`, each with a subscription and a
    running chat, on the production CopyOnWriteList and a real Journal."""
    from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
    from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
    from TwitchChannelPointsMiner.history import journal

    old = [_explicit(name) for name in names]
    miner = _miner(_followers_twitch(followed=()), old)
    miner.streamers = CopyOnWriteList(list(miner.streamers))
    miner.original_streamers = CopyOnWriteList(list(miner.original_streamers))
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    pool = miner.ws_pool = (_RealRemovalPool if real_pool else _TopicPool)(
        fail_for=fail_topics_for
    )
    for streamer in old:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    assert all(journal.JOURNAL.eligible(streamer) for streamer in old)
    return miner, old, pool


def _assert_operational(miner, old, pool, names, streamers, baselines):
    from TwitchChannelPointsMiner.history import journal

    assert _names(miner) == list(names)
    current = list(miner.streamers)
    # No torn-down object is tracked, and none twice.
    assert not any(streamer in current for streamer in old)
    assert len({id(streamer) for streamer in current}) == len(current)
    # The retirement finished for every old object, the failing step's
    # channel included.
    assert all(streamer.irc_chat.stopped for streamer in old)
    # The tracked objects record History and have a chat that runs, or can
    # start one: none holds an old chat or a chat marked retired.
    assert all(journal.JOURNAL.eligible(streamer) for streamer in current)
    assert all(streamer.explicitly_configured is True for streamer in current)
    old_chats = [streamer.irc_chat for streamer in old]
    assert all(
        streamer.irc_chat is None
        or (
            not any(streamer.irc_chat is chat for chat in old_chats)
            and not streamer.irc_chat.stopped
            and getattr(streamer.irc_chat, "retired", False) is not True
        )
        for streamer in current
    )
    # Every channel subscription is bound to a tracked object, one each.
    assert all(
        any(topic.streamer is streamer for streamer in current)
        for topic in pool.topics
        if topic.streamer is not None
    )
    assert sorted(
        topic.streamer.username
        for topic in pool.topics
        if topic.topic == "video-playback-by-id"
    ) == sorted(names)
    # The shared lists are the same objects, with a baseline per channel.
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert len(miner.original_streamers) == len(miner.streamers)


@pytest.mark.parametrize("real_pool", [False, True], ids=["topic-pool", "real-pool"])
@pytest.mark.parametrize(
    "revert_digest", [b"reverted", b"initial"], ids=["new-bytes", "exact-bytes"]
)
def test_a_streamers_revert_after_a_partial_removal_rebuilds_the_channels(
    monkeypatch, revert_digest, real_pool
):
    # #605: removing the second of two STREAMERS entries raises partway
    # (its topics are gone, the close fails). The next save lists both
    # again, under new bytes or the original file's exact bytes: both come
    # back fully working, as new objects, not the torn-down ones kept.
    from tests.test_runner import _blacklist_config

    miner, old, pool = _operational_miner(
        monkeypatch, ("one", "two"), fail_topics_for={"two"}, real_pool=real_pool
    )
    streamers, baselines = miner.streamers, miner.original_streamers
    initial = _blacklist_config([], ("one", "two"))
    reverted = _blacklist_config([], ("one", "two"))

    _drive_saves(
        monkeypatch,
        miner,
        initial,
        [
            (b"removed", _blacklist_config([], ())),
            (revert_digest, reverted),
            (revert_digest, reverted),
        ],
    )

    _assert_operational(miner, old, pool, ["one", "two"], streamers, baselines)


def test_a_failed_removal_retires_nothing_twice_and_its_recheck_still_runs(
    monkeypatch,
):
    # #605: a retry of the same saved file after the removal raised asks for
    # the removal again (for a kept channel's hand-over), which retires
    # nothing twice: the channels already left the lists. The category
    # recheck their removal asks for, which the raise skipped, still runs.
    from tests.test_runner import _blacklist_config, _watch_same_file_twice

    miner, old, pool = _operational_miner(
        monkeypatch, ("one", "two"), fail_topics_for={"one"}
    )
    streamers, baselines = miner.streamers, miner.original_streamers
    from TwitchChannelPointsMiner.history import journal

    retired = []
    real_retire = journal.JOURNAL.retire

    def retire(streamer):
        retired.append(streamer.username)
        real_retire(streamer)

    monkeypatch.setattr(journal.JOURNAL, "retire", retire)
    calls = []
    remove = TwitchChannelPointsMiner.remove_streamers

    def remove_streamers(self, names):
        calls.append(("remove", sorted(names)))
        remove(self, names)

    monkeypatch.setattr(TwitchChannelPointsMiner, "remove_streamers", remove_streamers)
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "refresh_categories",
        lambda _self, _config: calls.append("categories"),
    )
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "refresh_badge_drops",
        lambda _self, _config, check=False: None,
    )

    _watch_same_file_twice(
        monkeypatch,
        miner,
        _blacklist_config([], ("one", "two"), categories=["rust"]),
        _blacklist_config([], (), categories=["rust"]),
    )

    assert calls == [
        ("remove", ["one", "two"]),
        ("remove", ["one", "two"]),
        "categories",
    ]
    assert retired == ["one", "two"]
    _assert_operational(miner, old, pool, [], streamers, baselines)


_REMOVAL_STEPS = ("History", "topics", "chat", "report")


@pytest.mark.parametrize("position", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize(
    "failing",
    [
        frozenset(steps)
        for size in range(1, len(_REMOVAL_STEPS) + 1)
        for steps in itertools.combinations(_REMOVAL_STEPS, size)
    ],
    ids=lambda steps: "+".join(sorted(steps)),
)
def test_a_removal_step_that_raises_still_retires_every_channel(
    monkeypatch, position, failing
):
    # #605: whichever retirement steps raise, for the first, middle or last
    # removed channel, every other step and channel still runs, the removed
    # channels leave both lists, a channel another source keeps stays, and
    # the first error is raised once the lists are replaced.
    miner_module = importlib.import_module(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
    )
    from TwitchChannelPointsMiner.history import journal

    names = ["a", "b", "c"]
    target = names[position]
    miner, old, pool = _operational_miner(
        monkeypatch, names, fail_topics_for={target} if "topics" in failing else ()
    )
    kept = _category("kept")
    kept.explicitly_configured = True
    kept.irc_chat = FakeIrcChat()
    stay = _explicit("stay")
    miner.streamers[:] = [old[0], kept, old[1], stay, old[2]]
    miner.original_streamers[:] = [10, 20, 30, 40, 50]
    streamers, baselines = miner.streamers, miner.original_streamers
    retired = []
    real_retire = journal.JOURNAL.retire

    def retire(streamer):
        real_retire(streamer)
        retired.append(streamer.username)
        if "History" in failing and streamer.username == target:
            raise RuntimeError("History failed")

    monkeypatch.setattr(journal.JOURNAL, "retire", retire)
    real_chat = miner_module._retire_chat_after_unlock

    def retire_chat(owner, streamer):
        real_chat(owner, streamer)
        if "chat" in failing and streamer.username == target:
            raise RuntimeError("chat failed")

    monkeypatch.setattr(miner_module, "_retire_chat_after_unlock", retire_chat)
    reports = []

    def record_report(_miner, retained):
        reports.append([streamer.username for streamer in retained])
        if "report" in failing:
            raise RuntimeError("report failed")

    monkeypatch.setattr(
        TwitchChannelPointsMiner, "_record_daily_report_retirements", record_report
    )
    first = next(step for step in _REMOVAL_STEPS if step in failing)
    messages = {
        "History": "History failed",
        "topics": "offline injected websocket close failure",
        "chat": "chat failed",
        "report": "report failed",
    }

    with pytest.raises(RuntimeError) as raised:
        TwitchChannelPointsMiner.remove_streamers(miner, ["A", "kept", "b", " c "])

    assert str(raised.value) == messages[first]
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert list(miner.streamers) == [kept, stay]
    assert list(miner.original_streamers) == [20, 40]
    assert kept.explicitly_configured is False
    assert stay.explicitly_configured is True
    assert retired == names
    assert reports == [["kept", "stay"]]
    assert all(streamer.irc_chat.stopped for streamer in old)
    assert not kept.irc_chat.stopped
    assert not any(topic.streamer in old for topic in pool.topics)


def test_a_kept_channel_that_fails_its_hand_over_stays_and_the_rest_retire(
    monkeypatch,
):
    # #605: the hand-over of a channel another source keeps raises: it stays
    # tracked, and the removed channel after it is still retired.
    miner_module = importlib.import_module(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
    )

    miner, old, pool = _operational_miner(monkeypatch, ("gone",))
    kept = _category("kept")
    kept.explicitly_configured = True
    miner.streamers[:] = [kept, old[0]]
    miner.original_streamers[:] = [10, 20]
    real_set = miner_module._set_watch_streak

    def set_watch_streak(streamer, watch_streak):
        if streamer is kept:
            raise RuntimeError("hand-over failed")
        real_set(streamer, watch_streak)

    monkeypatch.setattr(miner_module, "_set_watch_streak", set_watch_streak)

    with pytest.raises(RuntimeError, match="hand-over failed"):
        TwitchChannelPointsMiner.remove_streamers(miner, ["kept", "gone"])

    assert list(miner.streamers) == [kept]
    assert list(miner.original_streamers) == [10]
    assert kept.explicitly_configured is False
    assert old[0].irc_chat.stopped
    assert not any(topic.streamer is old[0] for topic in pool.topics)


def _kept_handover_miner(monkeypatch):
    """A STREAMERS channel ("kept", streak on) a category also loads, plus
    a plain one ("gone"); the kept channel's first hand-over raises."""
    miner_module = importlib.import_module(
        "TwitchChannelPointsMiner.TwitchChannelPointsMiner"
    )
    miner, old, pool = _operational_miner(monkeypatch, ("gone",))
    kept = _category("kept")
    kept.explicitly_configured = True
    kept.settings = StreamerSettings(watch_streak=True, chat=ChatPresence.NEVER)
    miner.streamers[:] = [kept, old[0]]
    miner.original_streamers[:] = [10, 20]
    handovers = []
    real_set = miner_module._set_watch_streak

    def set_watch_streak(streamer, watch_streak):
        if streamer is kept and watch_streak is False:
            handovers.append(watch_streak)
            if len(handovers) == 1:
                raise RuntimeError("hand-over failed")
        real_set(streamer, watch_streak)

    monkeypatch.setattr(miner_module, "_set_watch_streak", set_watch_streak)
    return miner, kept, old[0], handovers


def test_a_failed_hand_over_is_retried_on_the_next_pass(monkeypatch):
    # #605 review round 1: the hand-over of a channel a category keeps
    # raises; the next poll of the same file asks for its removal again,
    # and it ends with the category's watch streak, as startup builds it.
    from tests.test_runner import _blacklist_config

    miner, kept, gone, handovers = _kept_handover_miner(monkeypatch)
    removed = _blacklist_config([], ())

    _drive_saves(
        monkeypatch,
        miner,
        _blacklist_config([], ("kept", "gone")),
        [(b"removed", removed), (b"removed", removed), (b"removed", removed)],
    )

    assert list(miner.streamers) == [kept]
    assert kept.explicitly_configured is False
    assert kept.settings.watch_streak is False
    assert len(handovers) == 2
    assert gone.irc_chat.stopped


def test_a_failed_hand_over_listed_again_is_configured_again(monkeypatch):
    # #605 review round 1: after a failed hand-over, the next save lists the
    # channel again: it is configured again with its entry's streak, and its
    # removal is no longer asked for.
    from tests.test_runner import _blacklist_config

    miner, kept, gone, handovers = _kept_handover_miner(monkeypatch)
    monkeypatch.setattr(Settings.streamer_settings, "watch_streak", True)
    listed = _blacklist_config([], ("kept",))

    _drive_saves(
        monkeypatch,
        miner,
        _blacklist_config([], ("kept", "gone")),
        [
            (b"removed", _blacklist_config([], ())),
            (b"listed", listed),
            (b"listed", listed),
        ],
    )

    assert list(miner.streamers) == [kept]
    assert kept.explicitly_configured is True
    assert kept.settings.watch_streak is True
    assert len(handovers) == 1
    assert gone.irc_chat.stopped


def test_a_reverted_watch_streak_edit_survives_a_failed_follow_reload(monkeypatch):
    # The save that unblocks "beta" also turns followers_watch_streak off;
    # the follow list doesn't load. The next save turns it back on: the
    # latest setting holds everywhere once the list loads.
    from tests.test_runner import _blacklist_config, _drive_watcher

    twitch = _followers_twitch(followed=("alpha", "beta"))
    answers = [None, ["alpha", "beta"]]
    twitch.get_followers = lambda **kwargs: (
        answers.pop(0)
        if answers
        else [
            "alpha",
            "beta",
        ]
    )
    miner = _miner(twitch, [_followed("alpha")], followers=True, watch_streak=True)
    miner.badge_drop_blacklist = {"beta"}
    initial = _blacklist_config(
        ["beta"], (), followers=True, followers_watch_streak=True
    )

    _drive_watcher(
        monkeypatch,
        miner,
        initial,
        [
            _blacklist_config([], (), followers=True, followers_watch_streak=False),
            _blacklist_config([], (), followers=True, followers_watch_streak=True),
            _blacklist_config([], (), followers=True, followers_watch_streak=True),
        ],
    )

    assert initial.MINE_CONFIG["followers_watch_streak"] is True
    assert miner.followers_watch_streak is True
    assert sorted(_names(miner)) == ["alpha", "beta"]
    assert all(streamer.settings.watch_streak is True for streamer in miner.streamers)


# --- Followers settings after an apply that didn't finish (#604) ----------


def _drive_follower_saves(monkeypatch, miner, initial, saves):
    """Run the config watcher for one poll per (digest, config) entry of
    `saves`; it stops after the last. An entry repeating the previous
    digest is a poll of an unchanged file, and b"initial" is the digest of
    the file the miner started with. Returns, per call of refresh_followers,
    the (followers, followers_watch_streak) it was given, and the polls
    that loaded the file."""
    from TwitchChannelPointsMiner import runner

    tick = [0]
    loads = []
    calls = []
    initial.__loaded_digest__ = b"initial"
    refresh_followers = TwitchChannelPointsMiner.refresh_followers

    def counted(self, mine_config, reload=False):
        calls.append(
            (mine_config.get("followers"), mine_config.get("followers_watch_streak"))
        )
        return refresh_followers(self, mine_config, reload=reload)

    def sleep(_interval):
        tick[0] += 1
        if tick[0] >= len(saves):
            miner.running = False

    def load(_path):
        loads.append(tick[0])
        return saves[tick[0] - 1][1]

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_followers", counted)
    monkeypatch.setattr(runner.time, "sleep", sleep)
    monkeypatch.setattr(runner, "_config_digest", lambda _path: saves[tick[0] - 1][0])
    monkeypatch.setattr(runner, "_load_config", load)
    runner._watch_config("config.py", miner, initial, 1)
    assert tick[0] == len(saves)
    return calls, loads


def _followers_config(followers, watch_streak, blacklist=(), **mine):
    from tests.test_runner import _blacklist_config

    return _blacklist_config(
        list(blacklist),
        (),
        followers=followers,
        followers_watch_streak=watch_streak,
        **mine,
    )


@pytest.mark.parametrize("revert_digest", [b"reverted", b"initial"])
def test_a_followers_revert_after_a_partly_failed_turn_on_restores_it(
    monkeypatch, revert_digest
):
    # Turning Followers on (and its streak off) fails for one followed
    # channel while another is tracked. The next save goes back to the values the miner
    # started with, under a new digest or as the very same bytes: they hold
    # in the shared config and the miner, the followed channel goes, and the
    # mined categories are looked at again for it, as turning Followers off
    # does.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    found = _category("found")
    miner = _miner(twitch, [found], followers=False, watch_streak=True)
    miner.ws_pool.submit = _raise_once(miner.ws_pool.submit)
    category_refreshes = []
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "refresh_categories",
        lambda self, mine_config: category_refreshes.append(
            mine_config.get("followers")
        ),
    )
    initial = _followers_config(False, True, categories=["rust"])
    revert = _followers_config(False, True, categories=["rust"])

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        initial,
        [
            (b"changed", _followers_config(True, False, categories=["rust"])),
            (revert_digest, revert),
            (revert_digest, revert),
            (revert_digest, revert),
        ],
    )

    # The apply that raised did turn Followers on and track a channel.
    assert calls == [(True, False), (False, True)]
    assert (
        initial.MINE_CONFIG["followers"],
        initial.MINE_CONFIG["followers_watch_streak"],
    ) == (False, True)
    assert miner.followers_enabled is False
    assert miner.followers_watch_streak is True
    assert _names(miner) == ["found"]
    assert "alpha" in miner.ws_pool.removed
    assert found.from_followers is False
    assert category_refreshes == [False]
    # Then nothing more: the unchanged polls don't load the file.
    assert loads == [1, 2]


@pytest.mark.parametrize("revert_digest", [b"reverted", b"initial"])
def test_a_followers_revert_after_the_follow_list_failed_restores_the_streak(
    monkeypatch, revert_digest
):
    # Turning Followers on gets no follow list: Followers stays off, but the
    # streak setting applies. Going back to the starting values restores it.
    twitch = _followers_twitch(followed=("alpha",))
    twitch.get_followers = lambda **kwargs: None
    miner = _miner(twitch, [], followers=False, watch_streak=True)
    initial = _followers_config(False, True)
    revert = _followers_config(False, True)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        initial,
        [
            (b"changed", _followers_config(True, False)),
            (revert_digest, revert),
            (revert_digest, revert),
        ],
    )

    assert calls == [(True, False), (False, True)]
    assert initial.MINE_CONFIG["followers"] is False
    assert initial.MINE_CONFIG["followers_watch_streak"] is True
    assert miner.followers_enabled is False
    assert miner.followers_watch_streak is True
    assert _names(miner) == []
    assert loads == [1, 2]


def test_a_streak_revert_after_a_follow_reload_that_raised_reaches_every_channel(
    monkeypatch,
):
    # Followers stays on. The save that unblocks "beta" turns the streak
    # off, and tracking beta raises. The next save turns the streak back
    # on: the setting and every followed channel's streak follow it.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    alpha = _followed("alpha")
    miner = _miner(twitch, [alpha], followers=True, watch_streak=True)
    miner.badge_drop_blacklist = {"beta"}
    miner.ws_pool.submit = _raise_once(miner.ws_pool.submit)
    initial = _followers_config(True, True, blacklist=["beta"])
    revert = _followers_config(True, True)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        initial,
        [
            (b"changed", _followers_config(True, False)),
            (b"reverted", revert),
            (b"reverted", revert),
        ],
    )

    assert calls == [(True, False), (True, True)]
    assert initial.MINE_CONFIG["followers_watch_streak"] is True
    assert miner.followers_watch_streak is True
    assert sorted(_names(miner)) == ["alpha", "beta"]
    assert all(streamer.settings.watch_streak is True for streamer in miner.streamers)
    assert loads == [1, 2]


def test_a_followed_channel_that_failed_to_load_is_loaded_by_the_next_reload(
    monkeypatch,
):
    # Turning Followers on, alpha's subscription fails: alpha is taken out
    # again, beta is loaded, and the error is logged rather than retried on
    # every poll. The next save reads the follow list again, as the switch
    # is already on, and builds alpha anew.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    miner = _miner(twitch, [], followers=False)
    miner.ws_pool.submit = _raise_once(miner.ws_pool.submit)
    initial = _followers_config(False, None)
    turned_on = _followers_config(True, None)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        initial,
        [
            (b"changed", turned_on),
            (b"changed", turned_on),
            (b"saved", _followers_config(True, None)),
            (b"saved", turned_on),
        ],
    )

    assert calls == [(True, None), (True, None)]
    assert twitch.follower_requests == [FollowersOrder.ASC, FollowersOrder.ASC]
    assert miner.followers_enabled is True
    assert sorted(_names(miner)) == ["alpha", "beta"]
    # The channel whose subscription failed was taken out and built anew,
    # with its topic: not adopted half-tracked.
    assert "alpha" in miner.ws_pool.removed
    assert sorted(
        str(topic)
        for topic in miner.ws_pool.topics
        if str(topic).startswith("video-playback-by-id.")
    ) == ["video-playback-by-id.id-alpha", "video-playback-by-id.id-beta"]
    assert loads == [1, 3]


def test_a_followed_channel_taken_out_after_a_failed_subscription_retires_its_chat(
    monkeypatch,
):
    # alpha's subscription fails once it has a chat (one a topic already
    # subscribed could have joined from an online check on another thread).
    # Taken out again, its chat is retired and stopped, so an online check
    # still in flight can't join it.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    miner = _miner(twitch, [], followers=False)
    miner.ws_pool.submit = _raise_once(miner.ws_pool.submit)
    built = []
    build = TwitchChannelPointsMiner._TwitchChannelPointsMiner__build_followed_streamer

    def build_with_chat(self, username):
        streamer = build(self, username)
        streamer.irc_chat = FakeIrcChat()
        built.append(streamer)
        return streamer

    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "_TwitchChannelPointsMiner__build_followed_streamer",
        build_with_chat,
    )

    assert miner.refresh_followers({"followers": True}) is False

    alpha = next(streamer for streamer in built if streamer.username == "alpha")
    assert _names(miner) == ["beta"]
    assert getattr(alpha.irc_chat, "retired", False) is True
    assert alpha.irc_chat.stopped is True
    beta = miner.streamers[0]
    assert getattr(beta.irc_chat, "retired", False) is False
    assert beta.irc_chat.stopped is False


class _FailingTopicPool(_TopicPool):
    """A _TopicPool whose submit also raises once, for the first topic of
    each name in `fail_submit_for`, before keeping it."""

    def __init__(self, fail_for=(), fail_submit_for=()):
        super().__init__(fail_for)
        self.fail_submit_for = set(fail_submit_for)

    def submit(self, topic):
        username = getattr(topic.streamer, "username", None)
        if username in self.fail_submit_for:
            self.fail_submit_for.discard(username)
            raise RuntimeError("offline injected websocket thread start failure")
        super().submit(topic)


def _tracked_followers_miner(monkeypatch, twitch, followed, pool):
    """A miner with Followers on, tracking `followed` with History, a chat
    and a playback topic each, on production CopyOnWriteLists."""
    from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList
    from TwitchChannelPointsMiner.classes.entities.PubsubTopic import PubsubTopic
    from TwitchChannelPointsMiner.history import journal

    old = [_followed(username) for username in followed]
    miner = _miner(twitch, old, followers=True)
    miner.streamers = CopyOnWriteList(list(miner.streamers))
    miner.original_streamers = CopyOnWriteList(list(miner.original_streamers))
    miner.badge_drop_blacklist = set()
    monkeypatch.setattr(journal, "JOURNAL", journal.Journal())
    miner.ws_pool = pool
    for streamer in old:
        streamer.channel_id = "id-" + streamer.username
        streamer.irc_chat = FakeIrcChat()
        pool.submit(PubsubTopic("video-playback-by-id", streamer=streamer))
    assert all(journal.JOURNAL.eligible(streamer) for streamer in old)
    return miner, old


def test_turning_followers_on_after_a_partly_failed_turn_off_builds_them_anew(
    monkeypatch,
):
    # Turning Followers off raises while alpha's topics are removed. The
    # next save turns it on again: both channels come back fully working,
    # as new objects, not the torn-down ones adopted as they are.
    from TwitchChannelPointsMiner.history import journal

    pool = _TopicPool(fail_for={"alpha"})
    miner, old = _tracked_followers_miner(
        monkeypatch,
        _followers_twitch(followed=("alpha", "beta")),
        ("alpha", "beta"),
        pool,
    )
    streamers, baselines = miner.streamers, miner.original_streamers
    on = _followers_config(True, None)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        _followers_config(True, None),
        [
            (b"off", _followers_config(False, None)),
            (b"on", on),
            (b"on", on),
        ],
    )

    assert calls == [(False, None), (True, None)]
    assert miner.followers_enabled is True
    assert sorted(_names(miner)) == ["alpha", "beta"]
    current = list(miner.streamers)
    assert not any(streamer in current for streamer in old)
    assert all(streamer.irc_chat.stopped for streamer in old)
    assert all(journal.JOURNAL.eligible(streamer) for streamer in current)
    assert all(
        any(topic.streamer is streamer for streamer in current)
        for topic in pool.topics
        if topic.streamer is not None
    )
    assert sorted(
        topic.streamer.username
        for topic in pool.topics
        if topic.topic == "video-playback-by-id"
    ) == ["alpha", "beta"]
    assert miner.streamers is streamers
    assert miner.original_streamers is baselines
    assert len(miner.original_streamers) == len(miner.streamers)
    assert loads == [1, 2]


def test_turning_followers_on_again_without_a_follow_list_retries_after_a_failed_turn_off(
    monkeypatch,
):
    # Turning Followers off raises while alpha's topics are removed (the
    # switch is already off). The next save turns it on again, but Twitch
    # returns no follow list: Followers stays off, and the next save tries
    # again although its follower settings match the ones last recorded.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    answers = [None, ["alpha", "beta"]]
    twitch.get_followers = lambda **kwargs: answers.pop(0)
    miner, _old = _tracked_followers_miner(
        monkeypatch, twitch, ("alpha", "beta"), _TopicPool(fail_for={"alpha"})
    )
    on = _followers_config(True, None)
    states = []
    refresh_followers = TwitchChannelPointsMiner.refresh_followers

    def recorded(self, mine_config, reload=False):
        try:
            return refresh_followers(self, mine_config, reload=reload)
        finally:
            states.append((self.followers_enabled, sorted(_names(self))))

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_followers", recorded)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        _followers_config(True, None),
        [
            (b"off", _followers_config(False, None)),
            (b"on", on),
            (b"on", on),
            (b"saved", _followers_config(True, None)),
            (b"saved", on),
        ],
    )

    assert calls == [(False, None), (True, None), (True, None)]
    # Off with nothing tracked, still off without the list, then loaded.
    assert states == [(False, []), (False, []), (True, ["alpha", "beta"])]
    assert miner.followers_enabled is True
    assert answers == []
    assert loads == [1, 2, 4]


def test_a_followers_revert_to_on_that_raises_is_retried_with_a_reload(
    monkeypatch,
):
    # Turning Followers off raises after it retired the followed channels.
    # The next save turns it back on, the very settings the watcher last
    # recorded, and that apply raises before it loads anything, once the
    # shared config already says on. The retry sees nothing left to change
    # in the settings, so only the pending follow-list reload makes it read
    # the list again.
    twitch = _followers_twitch(followed=("alpha", "beta"))
    miner = _miner(twitch, [_followed("alpha"), _followed("beta")], followers=True)
    on = _followers_config(True, None)
    reloads = []
    refresh_followers = TwitchChannelPointsMiner.refresh_followers

    def failing(self, mine_config, reload=False):
        reloads.append(reload)
        if len(reloads) == 1:
            refresh_followers(self, mine_config, reload=reload)
            raise RuntimeError("offline injected turn-off failure")
        if len(reloads) == 2:
            raise RuntimeError("offline injected turn-on failure")
        return refresh_followers(self, mine_config, reload=reload)

    monkeypatch.setattr(TwitchChannelPointsMiner, "refresh_followers", failing)

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        _followers_config(True, None),
        [
            (b"off", _followers_config(False, None)),
            (b"on", on),
            (b"on", on),
            (b"on", on),
        ],
    )

    # Off (raised), back on (raised before loading), then the retry.
    assert calls == [(False, None), (True, None), (True, None)]
    assert reloads == [False, False, True]
    assert miner.followers_enabled is True
    assert sorted(_names(miner)) == ["alpha", "beta"]
    # The pass after the retry finds nothing left to do.
    assert loads == [1, 2, 3]


def test_a_followers_revert_whose_retirement_raises_still_retires_and_rechecks(
    monkeypatch,
):
    # Turning Followers on raises at alpha's subscription, and taking alpha
    # out again raises too (beta is tracked). The next save turns it off
    # again, and retiring beta raises. The followed channels are gone all
    # the same, Followers is off, and the retry looks for them in the mined
    # categories, once.
    from TwitchChannelPointsMiner.classes.CopyOnWriteList import CopyOnWriteList

    twitch = _followers_twitch(followed=("alpha", "beta"))
    miner = _miner(twitch, [], followers=False)
    miner.streamers = CopyOnWriteList([])
    miner.original_streamers = CopyOnWriteList([])
    miner.ws_pool = _FailingTopicPool(
        fail_for={"alpha", "beta"}, fail_submit_for={"alpha"}
    )
    category_refreshes = []
    monkeypatch.setattr(
        TwitchChannelPointsMiner,
        "refresh_categories",
        lambda self, mine_config: category_refreshes.append(
            mine_config.get("followers")
        ),
    )
    off = _followers_config(False, None, categories=["rust"])

    calls, loads = _drive_follower_saves(
        monkeypatch,
        miner,
        _followers_config(False, None, categories=["rust"]),
        [
            (b"on", _followers_config(True, None, categories=["rust"])),
            (b"off", off),
            (b"off", off),
            (b"off", off),
        ],
    )

    # The retry applies the switch again, which has nothing left to do.
    assert calls == [(True, None), (False, None), (False, None)]
    assert miner.followers_enabled is False
    assert _names(miner) == []
    assert len(miner.original_streamers) == 0
    assert category_refreshes == [False]
    assert loads == [1, 2, 3]


@pytest.mark.parametrize("second_list", [["alpha"], None])
def test_a_campaign_sync_worker_that_failed_to_start_is_started_by_the_next_reload(
    monkeypatch, second_list
):
    # The followed channels claim Drops, and the campaign sync worker's
    # thread fails to start: the reload reports the failure, and the next
    # one, which finds every channel tracked already, starts the worker,
    # also when its own follow list doesn't load.
    started = []

    class _Thread:
        def __init__(self, target=None, args=(), name=None):
            self.name = name

        def start(self):
            if not started:
                started.append(False)
                raise RuntimeError("can't start new thread")
            started.append(True)

    twitch = _followers_twitch(followed=("alpha",))
    answers = [["alpha"], second_list]
    twitch.get_followers = lambda **kwargs: answers.pop(0)
    miner = _miner(twitch, [], followers=False)
    Settings.streamer_settings.claim_drops = True
    miner.sync_campaigns_thread = None
    monkeypatch.setattr(miner_module.threading, "Thread", _Thread)

    assert miner.refresh_followers({"followers": True}) is False
    assert _names(miner) == ["alpha"]
    assert miner.sync_campaigns_thread is None

    assert miner.refresh_followers({"followers": True}, reload=True) is (
        second_list is not None
    )
    assert _names(miner) == ["alpha"]
    assert started == [False, True]
    assert miner.sync_campaigns_thread is not None
    assert miner.sync_campaigns_thread.name == "Sync campaigns/inventory"
