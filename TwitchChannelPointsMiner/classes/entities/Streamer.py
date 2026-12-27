import heapq
import itertools
import json
import logging
import os
import time
from datetime import datetime
from threading import Lock, RLock, Thread
from typing import NamedTuple

from TwitchChannelPointsMiner.analytics_files import chart_file_name
from TwitchChannelPointsMiner.classes.Chat import (
    DEFAULT_GIFT_SUB_MESSAGE,
    ChatPresence,
    ThreadChat,
)
from TwitchChannelPointsMiner.classes.entities.Bet import BetSettings, DelayMode
from TwitchChannelPointsMiner.classes.entities.Stream import Stream
from TwitchChannelPointsMiner.classes.Settings import (
    ANALYTICS_FILE_MUTEX,
    Events,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.constants import URL, WATCH_STREAK_CLOCK_SKEW_SECONDS
from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION
from TwitchChannelPointsMiner.durable_files import (
    UNREADABLE_ERRORS,
    abandon_failed_write,
    flush_to_disk,
    fsync_directory,
    log_set_aside,
    require_shape,
    set_aside_unreadable,
)
from TwitchChannelPointsMiner.history import journal as history_journal
from TwitchChannelPointsMiner.utils import _millify

logger = logging.getLogger(__name__)

# Used to rank a streamer's tiers when the caller has no user-configured
# streamer_source_priority; mirrors the miner's default order.
DEFAULT_SOURCE_PRIORITY = (
    StreamerSource.STREAMERS,
    StreamerSource.FOLLOWERS,
    StreamerSource.CATEGORIES,
    StreamerSource.BADGES,
    StreamerSource.WILDCARD_CATEGORIES,
)
CATEGORY_TIER_SOURCES = frozenset(
    (StreamerSource.CATEGORIES, StreamerSource.WILDCARD_CATEGORIES)
)
DROP_DISCOVERY_SOURCES = CATEGORY_TIER_SOURCES | {StreamerSource.BADGES}


def discovery_sources(streamer):
    """Return every StreamerSource tier a streamer belongs to.

    from_category is also set on badge-campaign and wildcard streamers, so it
    only means the regular CATEGORIES tier when neither of those is set.
    Flags are read with getattr so lightweight stand-ins missing some
    attributes classify like a real Streamer.
    """
    is_badge = getattr(streamer, "from_badge_campaign", False) is True
    is_wildcard = getattr(streamer, "from_wildcard_category", False) is True
    sources = set()
    if is_badge:
        sources.add(StreamerSource.BADGES)
    if is_wildcard:
        sources.add(StreamerSource.WILDCARD_CATEGORIES)
    if (
        getattr(streamer, "from_category", False) is True
        and not is_badge
        and not is_wildcard
    ):
        sources.add(StreamerSource.CATEGORIES)
    if getattr(streamer, "from_followers", False) is True:
        sources.add(StreamerSource.FOLLOWERS)
    if getattr(streamer, "explicitly_configured", False) is True or not sources:
        sources.add(StreamerSource.STREAMERS)
    return frozenset(sources)


def discovery_source(streamer, source_priority=None):
    """Return the single tier a streamer is ranked under.

    A streamer that belongs to several tiers (for example one the user
    configured that is also followed) is placed in whichever the user ranks
    highest in streamer_source_priority, so the ordering the user chose
    applies to overlaps too.
    """
    sources = discovery_sources(streamer)
    for source in source_priority or DEFAULT_SOURCE_PRIORITY:
        if source in sources:
            return source
    for source in DEFAULT_SOURCE_PRIORITY:
        if source in sources:
            return source
    return StreamerSource.STREAMERS


def is_category_tier(streamer):
    """True for real category and wildcard-category discovery streamers.

    Badge-campaign streamers also carry from_category=True but are excluded.
    """
    sources = discovery_sources(streamer)
    return bool(sources & CATEGORY_TIER_SOURCES) and (
        StreamerSource.BADGES not in sources
    )


def stop_retired_chat(irc_chat, timeout=5):
    """The second half of Streamer.retire_chat(): stop a chat that
    Streamer.mark_chat_retired() returned, and wait up to `timeout` seconds
    for it to end. Safe to run from two threads for the same chat."""
    if irc_chat is not None and irc_chat.is_alive():
        irc_chat.stop()
        irc_chat.join(timeout=timeout)


def is_drop_discovered(streamer):
    """True for any streamer found to farm drops (category, wildcard or badge),
    regardless of which tier the user's priority ranks it under."""
    return bool(discovery_sources(streamer) & DROP_DISCOVERY_SOURCES)


# Serializes chat joins and leaves: online/offline changes arrive from both the
# websocket and the watch worker, and two joins must not both start the same
# ThreadChat. Module-level, so Streamer's __slots__ and copies are unaffected;
# it is reentrant because toggle_chat() calls leave_chat().
_chat_lifecycle_lock = RLock()

# How many online transitions Streamer.online_history keeps.
ONLINE_HISTORY_SIZE = 5

# Two reentrant locks per channel, keyed by username so a reloaded Streamer
# object for the same channel shares them; module-level for the same reason
# as the chat lock.
#
# The refresh lock is held for a whole stream-info refresh, network requests
# included. The main loop, the minute watcher and the websockets all refresh
# streamers, and overlapping refreshes could apply their replies in another
# order than Twitch answered them.
#
# The state lock is held only while a refresh applies its reply and runs the
# online/offline change it leads to, and by the websocket handlers that change
# or read that state. It is never held across a network request, so a
# websocket message never waits for Twitch. Take the refresh lock first when
# both are needed.
#
# The generation counts websocket stream-downs, requested refreshes and
# online/offline changes. A refresh that sees it move while its requests were
# out drops the reply: something newer than that reply happened meanwhile.
#
# The watch-streak lock keeps two milestone checks for one stream from
# overlapping: an older answer must not report a streak that a newer answer
# confirms. Keyed by username.
_streamer_refresh_locks: dict[str, RLock] = {}
_streamer_state_locks: dict[str, RLock] = {}
_streamer_watch_streak_locks: dict[str, Lock] = {}
_streamer_state_generations: dict[str, int] = {}
_streamer_state_locks_guard = Lock()


def _keyed_lock(locks, username):
    with _streamer_state_locks_guard:
        lock = locks.get(username)
        if lock is None:
            lock = locks[username] = RLock()
        return lock


def streamer_refresh_lock(username):
    """Return the lock that serializes this channel's stream-info refreshes."""
    return _keyed_lock(_streamer_refresh_locks, username)


def streamer_state_lock(username):
    """Return the lock that guards this channel's online state."""
    return _keyed_lock(_streamer_state_locks, username)


def streamer_watch_streak_lock(username):
    """Return the lock that keeps this channel's watch-streak checks from
    overlapping."""
    with _streamer_state_locks_guard:
        lock = _streamer_watch_streak_locks.get(username)
        if lock is None:
            lock = _streamer_watch_streak_locks[username] = Lock()
        return lock


def run_under_state_lock(username, action, name):
    """Run action() under the channel's state lock without waiting for it.

    At once when the lock is free; otherwise on a short-lived thread that
    waits for it. A refresh applying its reply holds the lock while it saves
    the watch-streak cache and joins or leaves chat, and a websocket handler
    must not wait for that: the socket's later messages would wait too.
    """
    lock = streamer_state_lock(username)
    if lock.acquire(blocking=False):
        try:
            action()
        finally:
            lock.release()
        return

    def deferred():
        with lock:
            try:
                action()
            except Exception:
                logger.error(
                    f"Exception raised in {name} for {username}", exc_info=True
                )

    Thread(target=deferred, name=f"{name}-{username}", daemon=True).start()


def streamer_state_generation(username):
    """Return this channel's state generation (see bump_streamer_state())."""
    with _streamer_state_locks_guard:
        return _streamer_state_generations.get(username, 0)


def bump_streamer_state(username):
    """Mark that something newer than any refresh reply in flight happened."""
    with _streamer_state_locks_guard:
        _streamer_state_generations[username] = (
            _streamer_state_generations.get(username, 0) + 1
        )


class StreamerSettings(object):
    __slots__ = [
        "make_predictions",
        "follow_raid",
        "claim_drops",
        "claim_moments",
        "watch_streak",
        "streak_only",
        "favorite",
        "points_limit",
        "community_goals",
        "bet",
        "chat",
        "gift_sub_thanks",
        "gift_sub_message",
    ]

    def __init__(
        self,
        make_predictions: bool | None = None,
        follow_raid: bool | None = None,
        claim_drops: bool | None = None,
        claim_moments: bool | None = None,
        watch_streak: bool | None = None,
        favorite: bool | None = None,
        points_limit: int | None = None,
        community_goals: bool | None = None,
        bet: BetSettings | None = None,
        chat: ChatPresence | None = None,
        gift_sub_thanks: bool | None = None,
        gift_sub_message: str | None = None,
        # Last, so configs that pass the earlier settings positionally keep
        # their meaning.
        streak_only: bool | int | None = None,
    ):
        self.make_predictions = make_predictions
        self.follow_raid = follow_raid
        self.claim_drops = claim_drops
        self.claim_moments = claim_moments
        self.watch_streak = watch_streak
        self.streak_only = streak_only
        self.favorite = favorite
        self.points_limit = points_limit
        self.community_goals = community_goals
        self.bet = bet
        self.chat = chat
        self.gift_sub_thanks = gift_sub_thanks
        self.gift_sub_message = gift_sub_message

    def default(self):
        for name in [
            "make_predictions",
            "follow_raid",
            "claim_drops",
            "claim_moments",
            "watch_streak",
        ]:
            if getattr(self, name) is None:
                setattr(self, name, True)
        if self.community_goals is None:
            self.community_goals = False
        if self.favorite is None:
            self.favorite = False
        if self.streak_only is None:
            self.streak_only = False
        if self.bet is None:
            self.bet = BetSettings()
        if self.chat is None:
            self.chat = ChatPresence.ONLINE
        if self.gift_sub_thanks is None:
            self.gift_sub_thanks = False
        if self.gift_sub_message is None:
            self.gift_sub_message = DEFAULT_GIFT_SUB_MESSAGE

    def __repr__(self):
        return f"StreamerSettings(make_predictions={self.make_predictions}, follow_raid={self.follow_raid}, claim_drops={self.claim_drops}, claim_moments={self.claim_moments}, watch_streak={self.watch_streak}, streak_only={self.streak_only}, favorite={self.favorite}, points_limit={self.points_limit}, community_goals={self.community_goals}, bet={self.bet}, chat={self.chat}, gift_sub_thanks={self.gift_sub_thanks}, gift_sub_message={self.gift_sub_message!r})"


class _Stored(NamedTuple):
    """A balance that was stored: an object of its own each time, which tells
    it from the same number."""

    points: int


# Numbers the sends of balance reads in the order they go out (see
# Streamer.start_balance_read), and the copies _Balance.renew makes. next()
# on them is one step, with no lock.
_READ_NUMBERS = itertools.count(1)
_COPIES = itertools.count(1)


class _Balance:
    """A place for one balance. See Streamer.start_balance_read. `settled` is
    False while only a read can tell whether the balance is right, as after
    some spends (Streamer.take_off_spend)."""

    __slots__ = ["_newest"]

    def __init__(self, stored: _Stored, settled: bool = True):
        # [(number of the read send it answers, 1 if unsettled else 0, number
        # of the copy, balance)]: send number 0 for a balance that answers no
        # read, which any answer stored here replaces. A heap of one entry,
        # so that each change is one step (see keep_answer).
        self._newest: list[tuple[int, int, int, _Stored]] = [
            (0, 0 if settled else 1, 0, stored)
        ]

    @property
    def stored(self) -> _Stored:
        return self._newest[0][3]

    @property
    def settled(self) -> bool:
        return self._newest[0][1] == 0

    def keep_answer(self, number: int, stored: _Stored) -> bool:
        """Store the answer to the read send numbered `number`, settled,
        unless the answer to a send numbered higher is here already (#684).
        True if it was stored.

        The comparison and the store are one step that takes no lock (a
        config reload stores answers while it holds a lock end() waits for,
        see Streamer.set_balance): heappushpop on a heap of one keeps the
        larger of the two entries in a single call that runs no Python code,
        so no other thread gets in between. Answers' send numbers differ, so
        the balances themselves decide nothing."""
        entry = (number, 0, 0, stored)
        # It hands back the entry it didn't keep.
        return heapq.heappushpop(self._newest, entry) is not entry

    def renew(self, unsettle: bool) -> None:
        """Put a new copy of the balance here in its place, unsettled if
        `unsettle`, else as settled as it was: something came in that a
        spend under way has to see (take_off_spend compares the stored
        object), though the number stays.

        One step as in keep_answer, and an answer to a later send that came
        in meanwhile stays: the copy keeps the entry's send number, and of
        two copies of one entry, the unsettled one stays, else the later."""
        number, unsettled, _copy, stored = self._newest[0]
        entry = (
            number,
            1 if unsettle else unsettled,
            next(_COPIES),
            _Stored(stored.points),
        )
        heapq.heappushpop(self._newest, entry)


class _Read(NamedTuple):
    """A balance read's send: the place its answer goes to and the send's
    number (see Streamer.start_balance_read)."""

    place: _Balance
    number: int

    @property
    def stored(self) -> _Stored:
        return self.place.stored

    @property
    def settled(self) -> bool:
        return self.place.settled


class Streamer(object):
    __slots__ = [
        "username",
        "from_followers",
        "from_category",
        "from_badge_campaign",
        "from_wildcard_category",
        "discovery_category_slugs",
        "explicitly_configured",
        "channel_id",
        "settings",
        "is_online",
        "is_watching",
        "stream_up",
        "online_at",
        "online_history",
        "offline_at",
        "_balance",
        "_first_balance",
        "_first_read",
        "_last_push_ns",
        "_push_lock",
        "community_goals",
        "minute_watched_requests",
        "viewer_is_mod",
        "activeMultipliers",
        "irc_chat",
        "stream",
        "raid",
        "history",
        "streamer_url",
        "mutex",
        "last_drop_watch_signature",
        "watch_streak_cache",
    ]

    def __init__(
        self,
        username,
        settings=None,
        from_category=False,
        explicitly_configured=False,
        from_badge_campaign=False,
        from_followers=False,
        from_wildcard_category=False,
        discovery_category_slugs=None,
    ):
        self.username: str = username.lower().strip()
        self.from_followers = from_followers
        self.from_category = from_category
        self.from_badge_campaign = from_badge_campaign
        self.from_wildcard_category = from_wildcard_category
        # Configured category slug(s) this channel was discovered under, so a
        # category refresh can map it back to its category before its first
        # stream update reports a game. None for channels not found that way.
        self.discovery_category_slugs = (
            set(discovery_category_slugs) if discovery_category_slugs else None
        )
        self.explicitly_configured = explicitly_configured
        self.channel_id: str = ""
        self.settings = settings
        self.is_online = False
        self.is_watching = False
        self.stream_up = 0
        self.online_at: float = 0
        # (broadcast ID, online_at) for the last few times the miner marked
        # this streamer online, oldest first: which broadcast was online when
        # Twitch sent a late message.
        self.online_history: tuple[tuple[str | None, float], ...] = ()
        self.offline_at: float = 0
        # Where the balance is, None while it is still where the first one
        # came. Replaced by each pushed balance (see start_balance_read).
        self._balance: _Balance | None = None
        # Holds (starting_balance, where the balance that came with it is)
        # once known. A dict, for its atomic setdefault: no lock, which end()
        # could wait for as a signal handler.
        self._first_balance: dict[str, tuple[int, _Balance]] = {}
        # Where the reads that go out before that put their answers.
        self._first_read = _Balance(_Stored(0))
        # When Twitch sent the newest PubSub message whose balance was
        # counted, and the lock for all stores but those of a read's answer:
        # they compare with it, or with another balance (take_off_spend).
        self._last_push_ns: int | None = None
        self._push_lock = Lock()
        self.community_goals = {}
        self.minute_watched_requests = None
        self.viewer_is_mod = False
        self.activeMultipliers = None
        self.irc_chat = None

        self.stream = Stream()

        self.raid = None
        self.history = {}
        self.last_drop_watch_signature = None
        self.watch_streak_cache = None

        self.streamer_url = f"{URL}/{self.username}"

        self.mutex = Lock()

    @property
    def channel_points(self) -> int:
        first = self._first_balance.get("first")
        return 0 if first is None else (self._balance or first[1]).stored.points

    @channel_points.setter
    def channel_points(self, balance: int) -> None:
        self.set_balance(balance)

    @property
    def starting_balance(self) -> int | None:
        """The first balance known for this channel, None while none is (its
        load failed, say): channel_points reads 0 until then, which isn't a
        balance to count gains from."""
        first = self._first_balance.get("first")
        return None if first is None else first[0]

    def start_balance_read(self) -> _Read:
        """Call right before a request for the balance goes out (each send,
        when it is retried), and give what it returns to set_balance with the
        answer.

        It holds the place the balance is in now. A balance that arrives
        while the request is out (a PubSub message, a goal contribution) puts
        a new place in, so an answer from before it ends up in one nobody
        reads any more (#661). That takes no lock, which end() could wait for
        as a signal handler, and no check another thread could get in after.
        A balance that arrives between this call and the send is kept as
        well, though the answer may be newer: the next read brings that one.

        Reads sent with no balance arriving in between share a place. It also
        holds a number, higher for each send, so there the answer to the send
        made last stays, whichever answer comes in last (#684). The number
        tells when the request was handed to the HTTP client, though, not
        when Twitch handled it: one that opens a connection first can reach
        Twitch after a read numbered later, and the answers carry no time of
        Twitch's fine enough to tell. So when an answer comes in after the
        answer to a later send and brings another balance, set_balance
        returns False: a read sent then goes out after both answers came in,
        which tells. Answers that come in in the order of their sends are
        taken as they come."""
        return _Read(self.__place(), next(_READ_NUMBERS))

    def __place(self) -> _Balance:
        first = self._first_balance.get("first")
        return self._first_read if first is None else self._balance or first[1]

    def set_balance(
        self,
        balance: int,
        payout: int = 0,
        read: _Read | None = None,
        sent_ns: int | None = None,
    ) -> bool:
        """Set the channel's balance. `payout` is what the balance already
        includes that was just earned: a first balance starts from before it.
        `read` is what start_balance_read returned for the send the balance
        answers; without it, the balance is news and replaces what is there.
        `sent_ns` is when Twitch sent the message the balance came in, in
        nanoseconds since the epoch: one sent before the last message counted
        here doesn't replace the balance (#664). One sent at the same moment,
        or without a send time, does. So does one sent before a refresh or a
        goal contribution and handled after it, if it is newer than the last
        message: those have no send time of Twitch's to compare with, and the
        local clock can be off.

        Returns False when only another read can tell the balance: `read`'s
        answer came in after the answer to a later send with another balance
        and wasn't kept, though it may be the newer one (see
        start_balance_read), and no balance came in since that would be newer
        than both. The balance is unsettled until a read is answered, as
        after some spends (take_off_spend). True otherwise."""
        # Twitch's numbers, unchecked so far (json reads 1e309 as infinity):
        # only whole ones are counted with, else the last balance stays.
        if type(balance) is not int:
            logger.debug(f"Ignoring a balance of {balance!r} for {self.username}")
            return True
        if read is not None:
            return self.__store_balance(balance, payout, read)
        # Messages can be handled on two websocket threads at once, so the
        # comparison and the store are one step. Only these messages and
        # take_off_spend take the lock: reading the balance and storing a
        # read's answer never wait for it, nor does end().
        with self._push_lock:
            if sent_ns is not None:
                if self._last_push_ns is not None and sent_ns < self._last_push_ns:
                    logger.debug(
                        f"Keeping the balance of {self.username}: the message with "
                        f"{balance} was sent before the last one counted"
                    )
                    return True
                self._last_push_ns = sent_ns
            return self.__store_balance(balance, payout)

    def take_off_spend(self, amount: int, before: _Stored) -> bool:
        """Take `amount`, which Twitch just accepted as spent, off the
        balance. `before` is what was stored in the place start_balance_read
        returned before the request went out.

        When another balance came in since (a PubSub message, a read's
        answer, another spend), it is kept, as it may include this spend or
        not. Only a new read tells (#682): False until one is answered or a
        message brings the balance, also for the spends after this one."""
        # One step for the messages, as in set_balance. The main thread can
        # hold the lock when end() stops it there, so end() may not take it.
        with self._push_lock:
            place = self.__place()
            now = place.stored
            unchanged = now is before
            settled = unchanged and place.settled
            # In a new place either way: the answer to a read that was sent
            # before this goes to the old one.
            self.__store_balance(
                now.points - amount if unchanged else now.points, 0, settled=settled
            )
            if place.stored is not now:
                # A read's answer, which takes no lock, came in just now, too
                # late to be kept. Another read brings the balance.
                self.__place().renew(unsettle=True)
                settled = False
            return settled

    def __store_balance(
        self,
        balance: int,
        payout: int,
        read: _Read | None = None,
        settled: bool = True,
    ) -> bool:
        if read is None:
            place = _Balance(_Stored(balance), settled)
        else:
            place = read.place
            if not place.keep_answer(read.number, _Stored(balance)):
                # The answer to a read sent later is here, though Twitch may
                # have handled this one after it (see start_balance_read).
                # Not logged: a handler's lock is a lock too.
                other = place.stored.points != balance
                # Seen by a spend under way like an answer that was kept,
                # also in a place a newer balance replaced meanwhile.
                place.renew(unsettle=other)
                # Only another read tells which balance is newer, unless they
                # are the same or a newer one came in since.
                return not other or place is not self.__place()
        start = balance - payout if type(payout) is int else balance
        # Both in one step: of two threads bringing the first balance, one
        # sets it, and a thread that sees a starting balance never sees the 0
        # from before it.
        first = self._first_balance.setdefault("first", (start, place))
        if read is None and first[1] is not place:
            # Not the first one, which is read from there: storing that again
            # could undo a newer balance another thread has set since.
            self._balance = place
        return True

    def __repr__(self):
        return f"Streamer(username={self.username}, channel_id={self.channel_id}, channel_points={_millify(self.channel_points)})"

    def __str__(self):
        return (
            f"{self.username} ({_millify(self.channel_points)} points)"
            if Settings.logger.less
            else self.__repr__()
        )

    def discovery_source(self):
        return discovery_source(self)

    def set_offline(self, broadcast_id=None, seen_live_at=None):
        """Mark the streamer offline.

        broadcast_id and seen_live_at describe the broadcast that ended when
        the stream already shows a newer one (an offline the miner missed).
        """
        if broadcast_id is None:
            live_snapshot = getattr(self.stream, "live_snapshot", None)
            if callable(live_snapshot):
                # One read of both: a refresh on another thread landing
                # between two reads would pair this broadcast's ID with the
                # next broadcast's last-seen time and record a late end.
                broadcast_id, snapshot_seen_live_at = live_snapshot()
                if seen_live_at is None:
                    # 0 (never seen live) still means "unknown" downstream.
                    seen_live_at = snapshot_seen_live_at or 0
            else:
                broadcast_id = self.stream.broadcast_id
        with history_journal.lifecycle_lock(self.username):
            went_offline = self.is_online is True
            if went_offline:
                self.offline_at = time.time()
                self.is_online = False
                ended_at, seen_live = self._last_seen_live_at(seen_live_at)
                bump_streamer_state(self.username)
                # History measures the watch-streak gap from the same time as
                # the cache below: when the broadcast was last seen live.
                history_journal.JOURNAL.record_offline(
                    self, broadcast_id, ended_at=ended_at if seen_live else None
                )
        if went_offline:
            # Stop the watch timers now rather than at the watcher's next
            # cycle, and keep them stopped until the stream is back online:
            # if the same broadcast comes back, its streak state carries on,
            # and the offline time must not count.
            stop = getattr(self.stream, "stop_watch_timers", None)
            if callable(stop):
                stop()

            if self.watch_streak_cache is not None:
                self.watch_streak_cache.mark_ended(
                    self.username,
                    broadcast_id,
                    ended_at=ended_at,
                    seen_live=seen_live,
                )

        self.toggle_chat()

        logger.info(
            f"{self} is Offline!",
            extra={
                "emoji": ":sleeping:",
                "event": Events.STREAMER_OFFLINE,
            },
        )

    def set_online(self, drops_description=None):
        # The transition and its History record happen together, so two
        # threads can't interleave them (see history/journal.py).
        with history_journal.lifecycle_lock(self.username):
            went_online = self.is_online is False
            if went_online:
                self.online_at = time.time()
                self.online_history = (getattr(self, "online_history", ()) or ()) + (
                    (self.stream.broadcast_id, self.online_at),
                )
                self.online_history = self.online_history[-ONLINE_HISTORY_SIZE:]
                self.is_online = True
                bump_streamer_state(self.username)
                history_journal.JOURNAL.record_live(self)
        if went_online:
            resume = getattr(self.stream, "resume_watch_streak", None)
            if callable(resume):
                resumed = resume() is True
            else:
                self.stream.init_watch_streak()
                resumed = False
            if resumed:
                # Back online on the broadcast the streak state belongs to (a
                # brief stream-down, or a refresh that failed): the same
                # broadcast, so its watched minutes, cap and claim carry on,
                # and its cache session is live again.
                if self.watch_streak_cache is not None:
                    self.watch_streak_cache.reopen(
                        self.username, self.stream.broadcast_id
                    )
            elif self.watch_streak_cache is not None:
                session = self.watch_streak_cache.ensure(
                    self.username,
                    self.stream.broadcast_id,
                    started_at=self.online_at,
                )
                if session is not None and session.ended_at is not None:
                    # A broadcast the cache had seen end is live again (marked
                    # offline before the miner restarted): reopen it, so its
                    # real end is recorded when it comes.
                    self.watch_streak_cache.reopen(
                        self.username, self.stream.broadcast_id
                    )
                # An award processed before this transition is not carried
                # over: receipt order can't tell this broadcast's award from a
                # late one for the previous broadcast. The milestone check
                # that follows going online confirms it from Twitch's data.
                if session is not None and session.claimed is True:
                    self.__clear_claimed_watch_streak()
                elif (
                    self.watch_streak_cache.claimed_at_for_logical_stream(
                        self.username,
                        self.stream.broadcast_id,
                        started_at=self.online_at,
                    )
                    is not None
                ):
                    # A broadcast that started less than 30 minutes after the
                    # previous one ended is the same Twitch stream for streak
                    # purposes. If that stream was already claimed, do not farm
                    # this continuation again.
                    self.__clear_claimed_watch_streak()
            if self.stream.watch_streak_missing is not True:
                # The cache survived the restart, but History's confirmation
                # event may not have been written by an older build (or the
                # broadcast was claimed before the miner reconnected). Record
                # it again so the live streak badge survives the restart.
                self._record_cached_watch_streak_claim()

        self.toggle_chat()

        online_message = (
            f"{self} is Online for {drops_description}"
            if drops_description
            else f"{self} is Online!"
        )
        logger.info(
            online_message,
            extra={
                "emoji": ":partying_face:",
                "event": Events.STREAMER_ONLINE,
            },
        )

    def __clear_claimed_watch_streak(self):
        clear = getattr(self.stream, "clear_claimed_watch_streak", None)
        if callable(clear):
            clear()
        else:
            self.stream.watch_streak_missing = False

    def _record_cached_watch_streak_claim(self):
        """Tell History that the durable cache says this stream is claimed.

        The confirmation event written when the streak was awarded is not in
        History yet when an older build missed it, and a restart starts a new
        in-memory state. The watch-streak cache still knows the current
        broadcast, or the logical stream it continues, was claimed, so write
        the confirmation again for the live streamer badge.
        """

        cache = getattr(self, "watch_streak_cache", None)
        broadcast_id = getattr(self.stream, "broadcast_id", None)
        if cache is None or broadcast_id in (None, ""):
            return False
        session = cache.get(self.username, broadcast_id)
        if session is not None and session.claimed is True:
            claimed_at = (
                session.claimed_at
                if session.claimed_at is not None
                else session.started_at
            )
        else:
            claimed_at = cache.claimed_at_for_logical_stream(
                self.username, broadcast_id, started_at=self.online_at
            )
        if claimed_at is None:
            return False
        history_journal.JOURNAL.record_watch_streak_confirmed(
            self, broadcast_id, achieved_at=claimed_at
        )
        return True

    def _last_seen_live_at(self, seen_live_at=None):
        """The earliest the broadcast that just went offline can have ended.

        offline_at is when the miner noticed, which can be any amount later
        (a missed stream-down, a network outage, a suspended machine). The
        last stream-info refresh proves the broadcast was still live then,
        so a gap measured from it is never shorter than the real one and a
        claim is never carried into a broadcast that started 30 or more
        minutes after the previous one ended.

        Returns (time, seen_live): seen_live is False when no live refresh is
        known and offline_at, which may be late, is the only time available.
        """
        last_seen = (
            getattr(self.stream, "live_seen_at", 0)
            if seen_live_at is None
            else seen_live_at
        ) or 0
        if 0 < last_seen <= self.offline_at:
            return last_seen, True
        return self.offline_at, False

    def print_history(self):
        return "; ".join(
            [
                f"{key} ({self.history[key]['counter']} times, {_millify(self.history[key]['amount'])} gained)"
                for key in sorted(self.history)
                if self.history[key]["counter"] != 0
            ]
        )

    def sent_before_online(self, sent_at):
        """Whether Twitch sent something at sent_at (epoch seconds) before the
        miner last marked this streamer online.

        Before that moment the miner may not have known about the current
        broadcast yet, so such a message can be about an earlier one. Compares
        Twitch's clock with the local one, so anything sent up to
        WATCH_STREAK_CLOCK_SKEW_SECONDS after counts too: a stream-down that
        may be stale is rechecked rather than applied, and an award that may
        be late is not credited to a broadcast the miner had only just found.
        """
        since = getattr(self, "online_at", 0) or 0
        return (
            sent_at is not None
            and since > 0
            and sent_at < since + WATCH_STREAK_CLOCK_SKEW_SECONDS
        )

    def broadcast_online_at(self, sent_at):
        """The broadcast the miner had marked online when Twitch sent
        something at sent_at, or None if that is older than the history."""
        for broadcast_id, online_at in reversed(
            getattr(self, "online_history", ()) or ()
        ):
            if online_at <= sent_at:
                return broadcast_id
        return None

    def update_history(self, reason_code, earned, counter=1, awarded_at=None):
        if reason_code not in self.history:
            self.history[reason_code] = {"counter": 0, "amount": 0}
        self.history[reason_code]["counter"] += counter
        self.history[reason_code]["amount"] += earned

        if reason_code == "WATCH_STREAK":
            # The channel lock keeps a broadcast transition from landing
            # between deciding which broadcast earned this and crediting it.
            run_under_state_lock(
                self.username,
                lambda: self.__credit_watch_streak(awarded_at),
                "watch-streak-award",
            )

    def __credit_watch_streak(self, awarded_at):
        if self.sent_before_online(awarded_at):
            # Delivered after the miner marked the current broadcast online,
            # but sent before (or too close to tell, on two clocks): earned on
            # whichever broadcast was online then, taking the earlier one when
            # it is too close to tell and the miner knew one. Credit it only if the cache tracks that
            # one (creating a session now would close the current
            # broadcast's), and leave the current broadcast's streak pending:
            # if the award was its own after all, the milestone check finds
            # it in Twitch's data.
            earned_on = self.broadcast_online_at(
                awarded_at - WATCH_STREAK_CLOCK_SKEW_SECONDS
            ) or self.broadcast_online_at(awarded_at)
            current = self.stream.watch_streak_broadcast_id or self.stream.broadcast_id
            if (
                earned_on not in (None, "", current)
                and self.watch_streak_cache is not None
                and self.watch_streak_cache.get(self.username, earned_on)
            ):
                self.watch_streak_cache.mark_claimed(self.username, earned_on)
            if earned_on != current:
                logger.info(
                    "[watch-streak] "
                    f"Twitch confirmed streak for streamer={self.username} on "
                    f"an earlier broadcast ({earned_on}); still pending for "
                    "this one"
                )
                return
        # Credited to the broadcast the streak state belongs to. A refresh
        # that found the next broadcast runs its transition in the same hold
        # of the state lock this runs under, so the two are never split. An
        # award processed just before such a refresh can still be the next
        # broadcast's (Twitch started it before the miner noticed): the
        # transition queues a milestone check, which confirms it from
        # Twitch's data instead of farming that broadcast up to the cap.
        credit = getattr(self.stream, "credit_watch_streak", None)
        if callable(credit):
            broadcast_id = credit()
        else:
            self.stream.watch_streak_missing = False
            broadcast_id = self.stream.broadcast_id
        if self.watch_streak_cache is not None:
            self.watch_streak_cache.mark_claimed(self.username, broadcast_id)
        logger.info(
            "[watch-streak] "
            f"Twitch confirmed streak for streamer={self.username}; "
            f"local watched={self.stream.minute_watched:.2f}m"
        )

    def stream_up_elapsed(self):
        return self.stream_up == 0 or ((time.time() - self.stream_up) > 120)

    def drops_condition(self, completed_campaign_ids=()):
        # A campaign the account has finished is skipped even while its drops
        # still read as watchable, until the next campaign sync strips them.
        has_watchable_campaign_drops = any(
            campaign.has_watchable_drops()
            for campaign in self.stream.campaigns
            if str(campaign.id) not in completed_campaign_ids
        )
        return (
            self.settings.claim_drops is True
            and self.is_online is True
            # and self.stream.drops_tags is True
            and self.stream.campaigns_ids != []
            and has_watchable_campaign_drops is True
        )

    def viewer_has_points_multiplier(self):
        return self.activeMultipliers is not None and len(self.activeMultipliers) > 0

    def total_points_multiplier(self):
        return (
            sum(
                map(
                    lambda x: x["factor"],
                    self.activeMultipliers,
                ),
            )
            if self.activeMultipliers is not None
            else 0
        )

    def get_prediction_window(self, prediction_window_seconds):
        delay_mode = self.settings.bet.delay_mode
        delay = self.settings.bet.delay
        if delay_mode == DelayMode.FROM_START:
            return min(delay, prediction_window_seconds)
        elif delay_mode == DelayMode.FROM_END:
            return max(prediction_window_seconds - delay, 0)
        elif delay_mode == DelayMode.PERCENTAGE:
            return prediction_window_seconds * delay
        else:
            return prediction_window_seconds

    # === ANALYTICS === #
    def persistent_annotations(self, event_type, event_text):
        event_type = event_type.upper()
        if event_type in ["WATCH_STREAK", "WIN", "PREDICTION_MADE", "LOSE"]:
            primary_color = (
                "#45c1ff"  # blue #45c1ff yellow #ffe045 green #36b535 red #ff4545
                if event_type == "WATCH_STREAK"
                else (
                    "#ffe045"
                    if event_type == "PREDICTION_MADE"
                    else ("#36b535" if event_type == "WIN" else "#ff4545")
                )
            )
            data = {
                "borderColor": primary_color,
                "label": {
                    "style": {"color": "#000", "background": primary_color},
                    "text": event_text,
                },
            }
            self.__save_json("annotations", data)

    def persistent_series(self, event_type="Watch"):
        self.__save_json("series", event_type=event_type)

    def __save_json(self, key, data=None, event_type="Watch"):
        # https://stackoverflow.com/questions/4676195/why-do-i-need-to-multiply-unix-timestamps-by-1000-in-javascript
        data = {} if data is None else data.copy()
        now = datetime.now().replace(microsecond=0)
        data.update({"x": round(datetime.timestamp(now) * 1000)})

        if key == "series":
            data.update({"y": self.channel_points})
            if event_type is not None:
                data.update({"z": event_type.replace("_", " ").title()})

        fname = os.path.join(Settings.analytics_path, chart_file_name(self.username))
        temp_fname = fname + ".temp"  # Temporary file name

        with ANALYTICS_FILE_MUTEX, self.mutex:
            # Read the current file before the temporary one is opened, so a
            # read that fails leaves no temporary file behind.
            json_data = {}
            if os.path.isfile(fname):
                try:
                    with open(fname, "rb") as analytics_file:
                        raw = analytics_file.read()
                except OSError as error:
                    # The disk refuses the read (EACCES after a permission
                    # change, EIO): like a refused write, keep the file as it
                    # is, skip this entry and let the payout's accounting go
                    # on (#613).
                    abandon_failed_write(temp_fname, fname, error)
                    return
                try:
                    json_data = json.loads(raw.decode("utf-8"))
                    require_shape(json_data, ("series", "annotations"))
                except UNREADABLE_ERRORS as error:
                    # Emptied or cut short by an unclean shutdown (#608), or
                    # JSON an entry can't be added to (#620): kept aside, and
                    # the file starts again with this entry.
                    try:
                        aside = set_aside_unreadable(fname)
                    except OSError as move_error:
                        # Can't be moved aside (a file bind-mounted on its
                        # own, a read-only folder): keep its bytes, skip
                        # this entry and let the payout's accounting go on.
                        abandon_failed_write(temp_fname, fname, move_error)
                        return
                    log_set_aside(logger, fname, aside, error)
                    json_data = {}
            json_data["version"] = ANALYTICS_DATA_VERSION
            if key not in json_data:
                json_data[key] = []
            json_data[key].append(data)

            # Write the temporary file and replace the original with it. Only
            # the dashboard and History read this file, so a disk that
            # refuses the write (or can't flush it, NotFlushed) keeps the
            # previous file and lets the caller, a points payout's
            # accounting, go on.
            try:
                with open(temp_fname, "w", encoding="utf-8") as temp_file:
                    json.dump(json_data, temp_file, indent=4)
                    flush_to_disk(temp_file)
                os.replace(temp_fname, fname)
            except OSError as error:
                abandon_failed_write(temp_fname, fname, error)
                return
            fsync_directory(os.path.dirname(fname))

    def leave_chat(self):
        with _chat_lifecycle_lock:
            self.__leave_chat()

    def __leave_chat(self):
        if self.irc_chat is not None:
            self.irc_chat.stop()
            if self.__chat_retired():
                return

            # Recreate a new thread to start again
            # raise RuntimeError("threads can only be started once")
            self.irc_chat = ThreadChat(
                self.irc_chat.username,
                self.irc_chat.token,
                self.username,
            )

    def __chat_retired(self):
        return getattr(self.irc_chat, "retired", False) is True

    def retire_chat(self, timeout=5):
        """Stop the chat of a streamer that is leaving the miner, and keep
        online/offline updates that are still in flight from joining it again.
        A streamer added back later gets a new ThreadChat."""
        stop_retired_chat(self.mark_chat_retired(), timeout=timeout)

    def mark_chat_retired(self):
        """The first half of retire_chat(): mark the current chat retired, so
        no online/offline update joins it again, and return it (or None) for
        stop_retired_chat(). Quick, so it can run under config_reload_lock;
        the chat returned is the one to stop even if the streamer is added
        back with a new chat meanwhile."""
        with _chat_lifecycle_lock:
            irc_chat = self.irc_chat
            if irc_chat is not None:
                irc_chat.retired = True
            return irc_chat

    def __join_chat(self):
        if self.irc_chat is not None and not self.__chat_retired():
            if self.irc_chat.is_alive() is False:
                if self.irc_chat.ident is not None:
                    # This thread already ran and ended (IRC died, or chat
                    # was stopped while waiting for TLS). A thread can only
                    # be started once, so start a fresh one.
                    self.irc_chat = ThreadChat(
                        self.irc_chat.username,
                        self.irc_chat.token,
                        self.username,
                    )
                self.irc_chat.settings = self.settings
                self.irc_chat.start()

    def toggle_chat(self):
        with _chat_lifecycle_lock:
            self.__toggle_chat()

    def __toggle_chat(self):
        if self.settings.chat == ChatPresence.ALWAYS:
            self.__join_chat()
        elif self.settings.chat != ChatPresence.NEVER:
            if self.is_online is True:
                if self.settings.chat == ChatPresence.ONLINE:
                    self.__join_chat()
                elif self.settings.chat == ChatPresence.OFFLINE:
                    self.leave_chat()
            else:
                if self.settings.chat == ChatPresence.ONLINE:
                    self.leave_chat()
                elif self.settings.chat == ChatPresence.OFFLINE:
                    self.__join_chat()

    def update_community_goal(self, community_goal):
        self.community_goals[community_goal.goal_id] = community_goal

    def delete_community_goal(self, goal_id):
        self.community_goals.pop(goal_id)
