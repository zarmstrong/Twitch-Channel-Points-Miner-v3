"""A RANDOM category sort keeps the channels it already tracks (#515).

Every badge Drop check and every category refresh drew a new random set and
retired the tracked channels missing from it, though they were still live
with Drops in the game. Only the Drops pick was kept.
"""

import logging
import random

import pytest

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.Exceptions import CategoryLookupFailedException
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from tests.test_auto_mine_badge_drops import FakeTwitch as BadgeFakeTwitch
from tests.test_auto_mine_badge_drops import _badge_check_miner, _badge_streamer_in
from tests.test_gql import _mixed_campaign_twitch
from tests.test_wildcard_categories import FakeTwitch as CategoryFakeTwitch
from tests.test_wildcard_categories import _bare_miner, _tracked

GAME = "Gray Zone Warfare"
SLUG = "gray-zone-warfare"
OPEN_ONLY = [{"id": "stage-1", "channels": []}]


@pytest.fixture
def keep_order_shuffle(monkeypatch):
    """A RANDOM sort that leaves the candidates in the order Helix sent them
    (most viewers first)."""
    monkeypatch.setattr(random, "shuffle", lambda items: None)


@pytest.fixture
def reverse_shuffle(monkeypatch):
    """A RANDOM sort that puts the candidates in reverse (fewest viewers of
    the window first)."""
    monkeypatch.setattr(random, "shuffle", lambda items: items.reverse())


def _open_game_twitch(monkeypatch, live, **kwargs):
    kwargs.setdefault("campaigns", OPEN_ONLY)
    return _mixed_campaign_twitch(monkeypatch, live=live, allow_listed=(), **kwargs)


def _record_category_logs(monkeypatch):
    messages = []
    monkeypatch.setattr(
        Twitch,
        "_Twitch__log_category",
        lambda self, message, **kwargs: messages.append(message),
    )
    return messages


FIVE_LIVE = {"a": 500, "b": 400, "c": 300, "d": 200, "e": 100}


def test_random_sort_keeps_admissible_incumbents_and_fills_the_rest(
    monkeypatch, keep_order_shuffle
):
    twitch = _open_game_twitch(monkeypatch, FIVE_LIVE)
    messages = _record_category_logs(monkeypatch)

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=3, sort_by="RANDOM", keep_usernames=["D", "e "]
    )

    # The draw would be a, b, c; the two tracked channels keep their places
    # and one slot is filled from the draw.
    assert usernames == ["d", "e", "a"]
    assert twitch.category_campaign_eligibility == {
        (SLUG, "d"): (1, 1),
        (SLUG, "e"): (1, 1),
        (SLUG, "a"): (1, 1),
    }
    assert (
        f"Selected 3 of 5 Drops-enabled live channels for '{GAME}' "
        "(limit: 3, sort: RANDOM, 2 already tracked kept)"
    ) in messages


def test_random_sort_does_not_keep_an_incumbent_missing_from_the_directory(
    monkeypatch, keep_order_shuffle
):
    twitch = _open_game_twitch(
        monkeypatch, FIVE_LIVE, directory_logins=["a", "b", "c", "e"]
    )

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=2, sort_by="RANDOM", keep_usernames=["d", "e"]
    )

    # d is live in the game but not listed with Drops this cycle.
    assert usernames == ["e", "a"]


def test_random_sort_never_returns_more_incumbents_than_the_limit(
    monkeypatch, keep_order_shuffle
):
    twitch = _open_game_twitch(monkeypatch, FIVE_LIVE)

    usernames = twitch.get_live_streamers_for_category(
        GAME,
        drops_enabled=True,
        limit=2,
        sort_by="RANDOM",
        keep_usernames=["e", "d", "c", "b"],
    )

    assert usernames == ["e", "d"]


def test_random_sort_keeps_the_drop_pick_ahead_of_incumbents(
    monkeypatch, keep_order_shuffle
):
    twitch = _open_game_twitch(monkeypatch, FIVE_LIVE)
    twitch.last_drop_pick_streamer = "c"

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=2, sort_by="RANDOM", keep_usernames=["d", "e"]
    )

    # The incumbents fill the limit; the pick still takes the last place.
    assert usernames == ["d", "c"]


def test_random_sort_does_not_duplicate_a_pick_that_is_an_incumbent(
    monkeypatch, keep_order_shuffle
):
    twitch = _open_game_twitch(monkeypatch, FIVE_LIVE)
    twitch.last_drop_pick_streamer = "e"

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=2, sort_by="RANDOM", keep_usernames=["e", "d"]
    )

    assert usernames == ["e", "d"]


def test_random_sort_incumbents_never_displace_allow_listed_channels(
    monkeypatch, keep_order_shuffle
):
    live = {"grayzonewarfare": 5, "big": 300, "mid": 200, "small": 100}
    twitch = _mixed_campaign_twitch(monkeypatch, live=live)

    usernames = twitch.get_live_streamers_for_category(
        GAME,
        drops_enabled=True,
        limit=2,
        sort_by="RANDOM",
        keep_usernames=["grayzonewarfare", "small", "mid"],
    )

    # The allow-listed channel is placed first (and only once); the
    # incumbents share what is left of the limit.
    assert usernames == ["grayzonewarfare", "small"]
    assert twitch.category_campaign_eligibility == {
        (SLUG, "grayzonewarfare"): (2, 2),
        (SLUG, "small"): (1, 2),
    }


def test_random_sort_drops_an_incumbent_that_lost_its_eligibility(
    monkeypatch, keep_order_shuffle
):
    # In a game with allow-listed campaigns an incumbent is kept only while
    # it can still earn one of them. Discovery only runs for such a game
    # beside a campaign open to every channel, which every channel can earn,
    # so the eligibility is stubbed to make one incumbent earn none.
    live = {"grayzonewarfare": 5, "big": 300, "mid": 200, "lost": 100}
    twitch = _mixed_campaign_twitch(monkeypatch, live=live)
    real_eligibility = Twitch._Twitch__campaign_eligibility

    def eligibility(login, campaign_logins_by_campaign):
        if login == "lost":
            return 0, len(campaign_logins_by_campaign)
        return real_eligibility(login, campaign_logins_by_campaign)

    monkeypatch.setattr(
        Twitch, "_Twitch__campaign_eligibility", staticmethod(eligibility)
    )

    usernames = twitch.get_live_streamers_for_category(
        GAME,
        drops_enabled=True,
        limit=3,
        sort_by="RANDOM",
        keep_usernames=["lost", "mid"],
    )

    assert usernames == ["grayzonewarfare", "mid", "big"]
    assert twitch.category_campaign_eligibility[(SLUG, "mid")] == (1, 2)


def _batch_lookups(calls):
    return [
        params["user_login"]
        for endpoint, params in calls
        if endpoint == "streams" and "user_login" in params
    ]


def _hide_from_game_pages(monkeypatch, hidden, batch_response=None):
    """Leave `hidden` out of the Helix pages for the game (as if discovery
    stopped before their page) and, when given, answer the batched
    `user_login` lookup with batch_response instead of the fake's."""
    helix_get = Twitch._Twitch__helix_get

    def get(self, endpoint, params):
        if endpoint == "streams" and "user_login" in params:
            response = helix_get(self, endpoint, params)
            return response if batch_response is None else batch_response
        response = helix_get(self, endpoint, params)
        if endpoint == "streams" and "game_id" in params:
            response = {
                **response,
                "data": [
                    stream
                    for stream in response.get("data") or []
                    if stream["user_login"] not in hidden
                ],
            }
        return response

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", get)


def test_random_sort_does_not_keep_an_incumbent_from_another_games_directory(
    monkeypatch, keep_order_shuffle
):
    # The directory page belongs to another game and the slug lookup fails,
    # so its listing is used as it is: it names the incumbent, which Helix
    # shows streaming that other game.
    calls = []
    twitch = _open_game_twitch(
        monkeypatch,
        FIVE_LIVE,
        calls=calls,
        directory_response={
            "data": {
                "game": {
                    "id": "other-game-id",
                    "streams": {"edges": [{"node": {"broadcaster": {"login": "inc"}}}]},
                }
            }
        },
    )
    monkeypatch.setattr(
        Twitch, "_Twitch__get_game_directory_slug", lambda self, game_id: None
    )
    _hide_from_game_pages(
        monkeypatch,
        set(),
        batch_response={
            "data": [{"user_login": "inc", "game_id": "other-game-id"}],
        },
    )

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=2, sort_by="RANDOM", keep_usernames=["inc"]
    )

    # As before #515: no Helix page for the game lists inc, so nothing is
    # selected and no eligibility is recorded for the game.
    assert usernames == []
    assert twitch.category_campaign_eligibility == {}
    assert _batch_lookups(calls) == [["inc"]]


def test_random_sort_confirms_an_incumbent_missing_from_the_pages_read(
    monkeypatch, keep_order_shuffle
):
    calls = []
    live = {**FIVE_LIVE, "inc": 50}
    twitch = _open_game_twitch(
        monkeypatch,
        live,
        calls=calls,
        directory_logins=list(live),
    )
    _hide_from_game_pages(monkeypatch, {"inc"})

    usernames = twitch.get_live_streamers_for_category(
        GAME,
        drops_enabled=True,
        limit=2,
        sort_by="RANDOM",
        keep_usernames=["inc", "gone"],
    )

    # gone is not in the directory, so only inc is looked up, in one request.
    assert usernames == ["inc", "a"]
    assert twitch.category_campaign_eligibility[(SLUG, "inc")] == (1, 1)
    assert _batch_lookups(calls) == [["inc"]]


def test_random_sort_confirms_an_incumbent_from_a_page_past_the_window(
    monkeypatch, keep_order_shuffle
):
    # Limit 1: the search window takes a, b and c and stops reading the page
    # before e, which it still lists live in the game.
    calls = []
    twitch = _open_game_twitch(monkeypatch, FIVE_LIVE, calls=calls)

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=1, sort_by="RANDOM", keep_usernames=["e"]
    )

    assert usernames == ["e"]
    assert _batch_lookups(calls) == []


@pytest.mark.parametrize(
    "batch_response",
    [{}, {"data": [], "rejected_status": 400}],
    ids=["failed", "rejected"],
)
def test_random_sort_does_not_keep_an_unconfirmed_incumbent(
    monkeypatch, keep_order_shuffle, batch_response
):
    live = {**FIVE_LIVE, "inc": 50}
    twitch = _open_game_twitch(monkeypatch, live, directory_logins=list(live))
    _hide_from_game_pages(monkeypatch, {"inc"}, batch_response=batch_response)

    usernames = twitch.get_live_streamers_for_category(
        GAME, drops_enabled=True, limit=2, sort_by="RANDOM", keep_usernames=["inc"]
    )

    assert usernames == ["a", "b"]
    assert (SLUG, "inc") not in twitch.category_campaign_eligibility


@pytest.mark.parametrize(
    "sort_by", ["VIEWERS_DESC", "ORDER", "VIEWERS_ASC", "STARTED_AT_DESC"]
)
def test_other_sorts_ignore_keep_usernames(monkeypatch, sort_by):
    def lookup(keep_usernames):
        calls = []
        live = {**FIVE_LIVE, "inc": 50}
        twitch = _open_game_twitch(
            monkeypatch, live, calls=calls, directory_logins=list(live)
        )
        # A RANDOM sort would look inc up on its own.
        _hide_from_game_pages(monkeypatch, {"inc"})
        usernames = twitch.get_live_streamers_for_category(
            GAME,
            drops_enabled=True,
            limit=2,
            sort_by=sort_by,
            keep_usernames=keep_usernames,
        )
        return usernames, calls

    with_keep, calls_with_keep = lookup(["e", "d", "inc"])
    without_keep, calls_without_keep = lookup(None)
    assert with_keep == without_keep
    assert calls_with_keep == calls_without_keep
    assert _batch_lookups(calls_with_keep) == []
    if sort_by == "VIEWERS_DESC":
        assert with_keep == ["a", "b"]


def test_random_sort_keeps_nothing_without_the_drops_directory(
    monkeypatch, keep_order_shuffle
):
    # With the Drops filter off the directory is never read, so nothing shows
    # an incumbent still has Drops: the draw is the same as before.
    def lookup(keep_usernames):
        twitch = _open_game_twitch(monkeypatch, FIVE_LIVE)
        return twitch.get_live_streamers_for_category(
            GAME,
            drops_enabled=False,
            limit=2,
            sort_by="RANDOM",
            keep_usernames=keep_usernames,
        )

    assert lookup(["e", "d"]) == lookup(None) == ["a", "b"]


def test_random_sort_partial_lookup_prefers_incumbents(monkeypatch, keep_order_shuffle):
    # The directory lists more channels than the first page of streams, so
    # discovery asks for a second page, which fails.
    twitch = _open_game_twitch(
        monkeypatch,
        {"a": 500, "b": 400},
        directory_logins=["a", "b", "x1", "x2"],
    )
    helix_get = Twitch._Twitch__helix_get

    def failing_second_page(self, endpoint, params):
        if endpoint == "streams" and "after" in params:
            return {}
        if endpoint == "streams" and "user_login" in params:
            # x1 was on the page that failed; its own lookup shows it live
            # in the game.
            return {
                "data": [{"user_login": "x1", "game_id": "gzw-id", "viewer_count": 1}]
            }
        return helix_get(self, endpoint, params)

    monkeypatch.setattr(Twitch, "_Twitch__helix_get", failing_second_page)

    with pytest.raises(CategoryLookupFailedException) as raised:
        twitch.get_live_streamers_for_category(
            GAME,
            drops_enabled=True,
            limit=2,
            sort_by="RANDOM",
            keep_usernames=["x1"],
        )

    assert raised.value.usernames == ["x1", "a"]


# End to end through the badge Drop check.


class OneGameCatalog:
    def eligible_badge_campaigns(
        self, owned_badges, completed_campaign_signatures=None
    ):
        return [
            {
                "game_slug": SLUG,
                "campaign": {"all_channels": True, "drops": []},
                "eligible_drops": [{"name": "Badge"}],
            }
        ]


class RealBadgeLookupTwitch(BadgeFakeTwitch):
    def __init__(self, real):
        super().__init__()
        self.real = real

    def get_live_streamers_for_category(self, selector, **kwargs):
        self.selectors.append((selector, kwargs))
        return self.real.get_live_streamers_for_category(selector, **kwargs)


def _badge_miner(real, streamers):
    miner = _badge_check_miner(RealBadgeLookupTwitch(real))
    miner.drop_badge_catalog = OneGameCatalog()
    miner.badge_drop_streamer_limit = 1
    miner.badge_drop_category_sort = "RANDOM"
    miner.streamers = list(streamers)
    miner.original_streamers = [10 * (index + 1) for index in range(len(streamers))]
    return miner


BADGE_LIVE = {"big": 300, "mid": 200, "small": 100, "tiny": 50}


def test_badge_check_keeps_a_live_badge_channel_across_checks(
    monkeypatch, reverse_shuffle, caplog
):
    # Limit 1: each check's draw puts small first, yet mid, still live with
    # Drops, stays. Before #515 every check retired it.
    real = _open_game_twitch(monkeypatch, BADGE_LIVE)
    incumbent = _badge_streamer_in("mid", SLUG)
    other_game = _badge_streamer_in("other-badge", "other-game")
    category = Streamer("category-channel", from_category=True)
    category.discovery_category_slugs = {SLUG}
    miner = _badge_miner(real, [incumbent, other_game, category])

    with caplog.at_level(logging.INFO):
        for _ in range(2):
            miner._TwitchChannelPointsMiner__auto_mine_badge_campaigns()

    assert [selector for selector, _ in miner.twitch.selectors] == [SLUG, SLUG]
    # Only the badge channels of this game are passed along.
    assert [kwargs["keep_usernames"] for _, kwargs in miner.twitch.selectors] == [
        ("mid",),
        ("mid",),
    ]
    assert "mid" in [streamer.username for streamer in miner.streamers]
    assert "small" not in [streamer.username for streamer in miner.streamers]
    assert "mid" not in miner.ws_pool.removed
    assert "retired badge Drop streamers: mid" not in caplog.text


def test_badge_check_retires_a_badge_channel_that_left_the_directory(
    monkeypatch, reverse_shuffle, caplog
):
    real = _open_game_twitch(
        monkeypatch, BADGE_LIVE, directory_logins=["big", "small", "tiny"]
    )
    miner = _badge_miner(real, [_badge_streamer_in("mid", SLUG)])

    with caplog.at_level(logging.INFO):
        miner._TwitchChannelPointsMiner__auto_mine_badge_campaigns()

    # The draw of big, small, tiny comes back reversed.
    assert [streamer.username for streamer in miner.streamers] == ["tiny"]
    assert miner.ws_pool.removed == ["mid"]
    assert "retired badge Drop streamers: mid" in caplog.text


# End to end through the category refresh.


class RealCategoryLookupTwitch(CategoryFakeTwitch):
    def __init__(self, real):
        super().__init__(eligible_categories=[SLUG], wildcard_categories=[])
        self.real = real

    def get_live_streamers_for_category(self, selector, **kwargs):
        self.selectors.append((selector, kwargs))
        return self.real.get_live_streamers_for_category(selector, **kwargs)


def _tracked_under(username, slug, wildcard=False):
    streamer = _tracked(username, wildcard=wildcard)
    streamer.discovery_category_slugs = {slug}
    return streamer


def test_category_refresh_keeps_live_tracked_channels(
    monkeypatch, keep_order_shuffle, caplog
):
    real = _open_game_twitch(monkeypatch, FIVE_LIVE)
    twitch = RealCategoryLookupTwitch(real)
    miner = _bare_miner(twitch)
    d = _tracked_under("d", SLUG)
    e = _tracked_under("e", SLUG)
    other_slug = _tracked_under("rust-channel", "rust")
    wildcard = _tracked_under("wild", SLUG, wildcard=True)
    badge = _badge_streamer_in("badge", SLUG)
    miner.streamers = [d, other_slug, wildcard, badge, e]
    miner.original_streamers = [10, 20, 30, 40, 50]

    with caplog.at_level(logging.INFO):
        miner._TwitchChannelPointsMiner__refresh_category_streamers(
            [SLUG],
            [],
            True,
            3,
            "RANDOM",
            "ORDER",
            ChatPresence.NEVER,
            logging.INFO,
        )

    # Only the preferred pass's channels of this category are passed along.
    assert [kwargs["keep_usernames"] for _, kwargs in twitch.selectors] == [("d", "e")]
    usernames = [streamer.username for streamer in miner.streamers]
    assert {"d", "e", "a"} <= set(usernames)
    assert "b" not in usernames and "c" not in usernames
    assert "d" not in miner.ws_pool.removed and "e" not in miner.ws_pool.removed
    retired = [
        record.getMessage()
        for record in caplog.records
        if "refresh retired stale Drop streamers" in record.getMessage()
    ]
    assert all("d" not in message.split(": ", 1)[1].split(", ") for message in retired)
    assert all("e" not in message.split(": ", 1)[1].split(", ") for message in retired)


def test_category_refresh_does_not_pass_blacklisted_channels(
    monkeypatch, keep_order_shuffle
):
    real = _open_game_twitch(monkeypatch, FIVE_LIVE)
    twitch = RealCategoryLookupTwitch(real)
    miner = _bare_miner(twitch)
    miner.streamers = [_tracked_under("d", SLUG), _tracked_under("e", SLUG)]
    miner.original_streamers = [10, 20]

    miner._TwitchChannelPointsMiner__refresh_category_streamers(
        [SLUG],
        ["E"],
        True,
        3,
        "RANDOM",
        "ORDER",
        ChatPresence.NEVER,
        logging.INFO,
    )

    assert twitch.selectors[0][1]["keep_usernames"] == ("d",)
