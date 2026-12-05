"""A config reload applies the Followers and Badge campaigns switches (#443).

The config watcher (runner._watch_config) calls refresh_followers and
refresh_badge_drops when MINE_CONFIG["followers"],
["followers_watch_streak"] or ["auto_mine_badge_drops"] change; these tests
drive those miner methods and compare what they leave with what startup
loads.
"""

import threading

import pytest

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
from tests.test_auto_mine_badge_drops import FakeCatalog
from tests.test_auto_mine_badge_drops import FakeTwitch as BadgeTwitch
from tests.test_wildcard_categories import FakeTwitch, _bare_miner


def _followers_twitch(followed=("alpha", "beta", "listed", "found", "banned")):
    twitch = FakeTwitch(eligible_categories=[], wildcard_categories=[])
    twitch.follower_requests = []

    def get_followers(order=None):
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
