import json
import logging
import threading
import time
from base64 import b64encode

from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.constants import DROP_ID

logger = logging.getLogger(__name__)

# The minute watcher posts for a watched stream about every 20 seconds. A
# longer gap between two successful posts means the stream was out of a watch
# slot (or the watcher stalled), and that time was not watched: count at most
# this much of it so minute_watched tracks real watch time.
MINUTE_WATCHED_MAX_STEP_SECONDS = 60

# With watch_streak_retry_rounds above 1: how long an unconfirmed streak rests
# after a round that isn't the last, and how long after a series of rounds
# began a broadcast that is still live gets another one. Both are measured on
# the monotonic clock.
WATCH_STREAK_RETRY_REST_MINUTES = 30
WATCH_STREAK_RETRY_SERIES_HOURS = 24

# Guards a stream's per-broadcast watch-streak state, so giving up on one
# broadcast's streak can't land after another thread has reset the state for
# the next broadcast.
_WATCH_STREAK_LOCK = threading.Lock()

# Stream.update_minute_watched() without a broadcast to check.
_ANY_BROADCAST = object()

# Accepted minute-watched time on one broadcast without a WATCH or
# WATCH_STREAK points payout, after which the minute watcher warns that
# Twitch may have stopped crediting its watch_event_transport. Twitch pays
# WATCH points about every 5 minutes of watching.
WATCH_CREDIT_CHECK_MINUTES = 15

# Guards a stream's watch-credit state (see record_accepted_watch): the
# minute watcher adds accepted time, the PubSub thread clears it on a payout.
# A leaf lock: nothing else is taken while it is held. It is taken alone or
# inside _WATCH_STREAK_LOCK (record_accepted_watch), never the other way.
_WATCH_CREDIT_LOCK = threading.Lock()


class Stream(object):
    __slots__ = [
        "broadcast_id",
        "title",
        "game",
        "tags",
        "drops_tags",
        "campaigns",
        "campaigns_ids",
        "channel_campaign_ids",
        "campaigns_ids_game_slug",
        "answered_campaigns_ids",
        "closed_quest_refresh_ids",
        "viewers_count",
        "spade_url",
        "watch_credit_broadcast_id",
        "watch_credit_unpaid_seconds",
        "watch_credit_warned",
        "watch_credit_warning_due",
        "__watch_credit_accepted_at",
        "payload",
        "watch_streak_missing",
        "watch_streak_checked_at",
        "watch_streak_final_checks",
        "watch_streak_missed_reported",
        "watch_streak_check_due",
        "watch_streak_broadcast_id",
        "watch_streak_transition_to",
        "watch_streak_round",
        "watch_streak_round_baseline",
        "watch_streak_resting_until",
        "watch_streak_series_started_at",
        "watch_streak_series_given_up",
        "minute_watched",
        "watch_slot_minutes",
        "live_seen_at",
        "__last_update",
        "__refresh_requested",
        "__minute_watched_timestamp",
        "__watch_slot_timestamp",
        "__timers_stopped",
    ]

    def __init__(self):
        self.broadcast_id = None

        self.title = None
        self.game = {}
        self.tags = []

        self.drops_tags = False
        self.campaigns = []
        self.campaigns_ids = []
        # The subset of campaigns_ids Twitch advertised on this channel itself.
        self.channel_campaign_ids = []
        # The category campaigns_ids were resolved for.
        self.campaigns_ids_game_slug = None
        # The campaigns_ids list Twitch's answer to the channel's query gave,
        # the same object, or None after a check whose query failed. (One that
        # failed after an empty answer for the same game leaves that answer
        # standing.) An empty campaigns_ids says the channel has no campaign
        # only when it is this list (see Twitch.__stream_left_its_campaigns).
        self.answered_campaigns_ids = None
        # The closed quests a refresh was already requested for on this
        # broadcast (see Twitch.__category_drops_condition). A frozenset,
        # replaced whole, never changed in place.
        self.closed_quest_refresh_ids: frozenset[str] = frozenset()

        self.viewers_count = 0
        self.__last_update: float = 0
        # Set by request_refresh(): the next online check must ask Twitch.
        self.__refresh_requested = False

        self.spade_url = None
        # Accepted minute-watched time Twitch hasn't paid WATCH points for
        # yet (see record_accepted_watch), and the broadcast it belongs to.
        self.watch_credit_broadcast_id = None
        self.watch_credit_unpaid_seconds: float = 0
        self.watch_credit_warned = False
        # The unpaid seconds of a broadcast that reached the limit, until a
        # take_watch_credit_warning() logs it (a new broadcast keeps it).
        self.watch_credit_warning_due: float | None = None
        self.__watch_credit_accepted_at: float | None = None
        self.payload = None
        self.live_seen_at: float = 0
        # The broadcast a missed-offline transition was last claimed for.
        self.watch_streak_transition_to = None

        self.init_watch_streak()

    def encode_payload(self) -> dict:
        return Stream.encode(self.payload)

    @staticmethod
    def encode(payload) -> dict:
        """The minute-watched request body for ``payload``."""
        json_event = json.dumps(payload, separators=(",", ":"))
        return {"data": (b64encode(json_event.encode("utf-8"))).decode("utf-8")}

    def update(
        self,
        broadcast_id,
        title,
        game,
        tags,
        viewers_count,
        seen_live_at=None,
    ):
        """Apply a stream-info response.

        Callers hold the streamer's refresh lock (streamer_refresh_lock()),
        so refreshes of one stream never overlap and replies apply in the
        order Twitch answered them, and its state lock while applying.
        """
        now = time.time()
        # When Twitch last showed this stream live: the caller's request time
        # when given, since the response may arrive (and be applied) later.
        seen = now if seen_live_at is None else float(seen_live_at)
        # #343 temporary workaround
        tags = tags or []
        # ------------------------
        # Applied as one step, so live_snapshot() never pairs one broadcast's
        # ID with another's time and two responses can't interleave.
        with _WATCH_STREAK_LOCK:
            if broadcast_id != self.broadcast_id:
                # What Twitch advertised on the last broadcast proves nothing
                # about this one.
                self.channel_campaign_ids = []
                self.closed_quest_refresh_ids = frozenset()
            self.title = title.strip()
            self.game = game
            self.tags = tags
            self.viewers_count = viewers_count
            self.drops_tags = (
                DROP_ID in [tag["id"] for tag in self.tags] and self.game != {}
            )
            self.__last_update = now
            self.__refresh_requested = False
            self.broadcast_id = broadcast_id
            self.live_seen_at = seen

        logger.debug(f"Update: {self}")

    def __repr__(self):
        return f"Stream(title={self.title}, game={self.__str_game()}, tags={self.__str_tags()})"

    def __str__(self):
        return f"{self.title}" if Settings.logger.less else self.__repr__()

    def __str_tags(self):
        return (
            None
            if self.tags == []
            else ", ".join([tag["localizedName"] for tag in self.tags])
        )

    def __str_game(self):
        return None if self.game in [{}, None] else self.game["displayName"]

    def game_name(self):
        return None if self.game in [{}, None] else self.game["name"]

    def game_id(self):
        return None if self.game in [{}, None] else self.game["id"]

    def update_required(self):
        return (
            self.__last_update == 0
            or self.__refresh_requested
            or self.update_elapsed() >= 120
        )

    def update_elapsed(self):
        return 0 if self.__last_update == 0 else (time.time() - self.__last_update)

    def request_refresh(self):
        """Make the next online check fetch stream info again, including the
        minute watcher's, which otherwise waits for its staleness window."""
        with _WATCH_STREAK_LOCK:
            self.__refresh_requested = True

    def refresh_requested(self):
        return self.__refresh_requested

    def live_snapshot(self):
        """Return (broadcast_id, live_seen_at) as one consistent pair."""
        with _WATCH_STREAK_LOCK:
            return self.broadcast_id, self.live_seen_at

    def init_watch_streak(self):
        with _WATCH_STREAK_LOCK:
            self.__init_watch_streak_locked()

    def resume_watch_streak(self):
        """Keep the streak state if it belongs to the current broadcast,
        otherwise reset it for this one. Returns whether it was kept.

        Going offline and back online on the same broadcast ID is the same
        broadcast: its watched minutes, watch_streak_max_minutes budget and
        retry rounds carry on instead of starting over. The timers start
        again from the next post and cycle (see stop_watch_timers()).
        """
        with _WATCH_STREAK_LOCK:
            if (
                self.broadcast_id not in (None, "")
                and self.watch_streak_broadcast_id == self.broadcast_id
            ):
                self.__minute_watched_timestamp: float = 0
                self.__watch_slot_timestamp: float = 0
                self.__timers_stopped = False
                return True
            self.__init_watch_streak_locked()
            return False

    def __init_watch_streak_locked(self):
        # The broadcast this state belongs to. broadcast_id itself can
        # move to the next broadcast on a refresh before the transition
        # resets this state for it.
        self.watch_streak_broadcast_id = self.broadcast_id
        self.watch_streak_missing = True
        self.watch_streak_checked_at = 0
        # Answered milestone checks after a streak_only window closed.
        self.watch_streak_final_checks = 0
        # A failure to earn this broadcast's streak was already logged.
        self.watch_streak_missed_reported = False
        # A milestone check queued for the minute watcher's budgeted
        # rechecks, ahead of the usual watched-minutes wait.
        self.watch_streak_check_due = False
        self.minute_watched: float = 0
        self.__minute_watched_timestamp = 0
        # Time holding a watch slot, whether or not Twitch accepted the
        # minute-watched posts: what watch_streak_max_minutes measures,
        # so a channel whose posts keep failing still lets its slot go.
        self.watch_slot_minutes: float = 0
        self.__watch_slot_timestamp = 0
        self.__timers_stopped = False
        # The retry rounds (watch_streak_retry_rounds). The baseline is what
        # watch_streak_minutes() read when the round began, so each round
        # gets a full budget without resetting minute_watched, which other
        # checks read too.
        self.watch_streak_round = 1
        self.watch_streak_round_baseline: float = 0
        # Monotonic time the rest between two rounds ends; None outside one.
        self.watch_streak_resting_until: float | None = None
        self.watch_streak_series_started_at = time.monotonic()
        # The last of several rounds ended without a confirmation.
        self.watch_streak_series_given_up = False

    def claim_broadcast_transition(self, previous_broadcast_id, broadcast_id):
        """Claim the missed-offline move from one broadcast to the next.

        Several threads refresh a stream, and each can see the same change.
        Only the first claim wins, and only while the streak state still
        belongs to the previous broadcast, so the next broadcast's counters
        are reset once, not again by a slower check.
        """
        with _WATCH_STREAK_LOCK:
            if self.watch_streak_broadcast_id != previous_broadcast_id:
                return False
            if self.watch_streak_transition_to == broadcast_id:
                return False
            self.watch_streak_transition_to = broadcast_id
            return True

    def watch_streak_check_snapshot(self):
        """Return (broadcast the streak state belongs to, watched minutes,
        answered final checks).

        Read together, so a check never pairs one broadcast's minutes or
        final-check count with the next broadcast's state.
        """
        with _WATCH_STREAK_LOCK:
            return (
                self.watch_streak_broadcast_id or self.broadcast_id,
                self.minute_watched,
                self.watch_streak_final_checks,
            )

    def record_final_watch_streak_check(self, broadcast_id):
        """Count an answered check made after a streak_only window closed,
        unless the state has been reset for another broadcast since: a slow
        check of the old broadcast must not count for the new one.
        """
        with _WATCH_STREAK_LOCK:
            if (self.watch_streak_broadcast_id or self.broadcast_id) != broadcast_id:
                return False
            self.watch_streak_final_checks += 1
            return True

    def credit_watch_streak(self):
        """Clear the pending streak for an award; return its broadcast.

        The broadcast is the one this streak state belongs to, read in the
        same locked step as the clear, so a reset for the next broadcast
        can't land in between and receive this award.
        """
        with _WATCH_STREAK_LOCK:
            self.__clear_earned_watch_streak_locked()
            return self.watch_streak_broadcast_id or self.broadcast_id

    def clear_claimed_watch_streak(self):
        """Clear the pending streak of a broadcast already known claimed."""
        with _WATCH_STREAK_LOCK:
            self.__clear_earned_watch_streak_locked()

    def __clear_earned_watch_streak_locked(self):
        # Every award and confirmation ends the series too, so no later
        # round makes an earned streak pending again.
        self.watch_streak_missing = False
        self.watch_streak_resting_until = None
        self.watch_streak_series_given_up = False

    def confirm_watch_streak_for(self, broadcast_id):
        """Clear the pending streak if it still belongs to broadcast_id.

        A check started on one broadcast must not clear the next one's
        streak: the ID test and the clear happen under the lock that the
        per-broadcast reset also takes.
        """
        with _WATCH_STREAK_LOCK:
            if (self.watch_streak_broadcast_id or self.broadcast_id) != broadcast_id:
                return False
            self.__clear_earned_watch_streak_locked()
            return True

    def stop_waiting_for_watch_streak(self, max_minutes):
        """Stop treating the streak as pending once max_minutes are watched
        in the current round.

        Checked and changed together under the lock, so the minutes read are
        the current broadcast's. Returns whether the streak was given up.
        """
        with _WATCH_STREAK_LOCK:
            if self.watch_streak_missing is not True or (
                self.__watch_streak_round_minutes_locked() < max_minutes
            ):
                return False
            self.watch_streak_missing = False
            return True

    def take_missed_watch_streak(
        self,
        broadcast_id,
        *,
        max_minutes=None,
        window_minutes=None,
        required_final_checks=None,
    ):
        """Decide and snapshot a pending streak given up on, once per broadcast.

        Checks under the state lock that the state still belongs to
        ``broadcast_id`` and that the caller's give-up condition still holds:

        - with ``max_minutes``, the minutes counting toward
          watch_streak_max_minutes in the current round reached the cap; the
          pending flag is cleared because the miner stops prioritizing the
          streak;
        - with ``window_minutes`` and ``required_final_checks``, the
          streak_only window closed and that many final milestone checks
          answered without confirming it. The pending flag stays set, so a
          late confirmation or award still clears it.

        The first caller to meet the condition marks the broadcast as
        reported and returns ``(broadcast ID, watched minutes, the round's
        cap minutes, final checks)``; a changed broadcast, a condition that no
        longer holds, or a second caller returns ``None``. Callers decide
        failure from Twitch's milestone data, never from the absence of a
        ``WATCH_STREAK`` points message: the first broadcast of a streak
        advances the milestone without sending one.
        """
        cap_mode = max_minutes is not None
        final_check_mode = (
            window_minutes is not None and required_final_checks is not None
        )
        if cap_mode == final_check_mode:
            raise ValueError(
                "give either max_minutes or window_minutes with "
                "required_final_checks"
            )
        with _WATCH_STREAK_LOCK:
            if self.__watch_streak_unreported_locked(broadcast_id) is not True:
                return None
            if cap_mode:
                if self.__watch_streak_round_minutes_locked() < max_minutes:
                    return None
                self.watch_streak_missing = False
            elif (self.minute_watched or 0) < window_minutes or (
                self.watch_streak_final_checks or 0
            ) < required_final_checks:
                return None
            self.watch_streak_missed_reported = True
            return self.__missed_watch_streak_snapshot_locked()

    def finish_watch_streak_round(self, broadcast_id, *, max_minutes, rounds):
        """End the current one of several rounds once it used up its budget.

        In one locked step: the state must still belong to ``broadcast_id``,
        with a pending streak not reported as missed and max_minutes counted
        in this round. A round before the last then rests for
        WATCH_STREAK_RETRY_REST_MINUTES; the last one gives the streak up
        like take_missed_watch_streak(). Either way the streak stops being
        pending, so a second call returns ``None``.

        Returns ``(take_missed_watch_streak()'s snapshot, the round, whether
        it rests)``, or ``None`` when a condition doesn't hold.
        """
        with _WATCH_STREAK_LOCK:
            if (
                self.__watch_streak_unreported_locked(broadcast_id) is not True
                or self.__watch_streak_round_minutes_locked() < max_minutes
            ):
                return None
            self.watch_streak_missing = False
            rests = self.watch_streak_round < rounds
            if rests:
                self.watch_streak_resting_until = (
                    time.monotonic() + WATCH_STREAK_RETRY_REST_MINUTES * 60
                )
            else:
                self.watch_streak_missed_reported = True
                self.watch_streak_series_given_up = True
            return (
                self.__missed_watch_streak_snapshot_locked(),
                self.watch_streak_round,
                rests,
            )

    def start_due_watch_streak_round(self):
        """Make the streak pending again when its next round is due.

        That is when a round's rest is over, or, after the last round ended
        unconfirmed, once WATCH_STREAK_RETRY_SERIES_HOURS have passed since
        the first round began: a new series then starts at round 1. An award
        or confirmation clears both states, so an earned streak never comes
        back, and neither does one whose broadcast has been replaced.

        Queues a milestone check: Twitch may have confirmed the streak in the
        meantime without a points message. Returns ``(broadcast ID, round,
        whether a new series started)``, or ``None`` when nothing is due.
        """
        with _WATCH_STREAK_LOCK:
            broadcast_id = self.watch_streak_broadcast_id or self.broadcast_id
            if self.watch_streak_missing is True or broadcast_id != self.broadcast_id:
                return None
            now = time.monotonic()
            new_series = False
            if self.watch_streak_resting_until is not None:
                if now < self.watch_streak_resting_until:
                    return None
                self.watch_streak_round += 1
            elif (
                self.watch_streak_series_given_up is True
                and now - self.watch_streak_series_started_at
                >= WATCH_STREAK_RETRY_SERIES_HOURS * 3600
            ):
                new_series = True
                self.watch_streak_round = 1
                self.watch_streak_series_started_at = now
                self.watch_streak_series_given_up = False
                self.watch_streak_missed_reported = False
            else:
                return None
            self.watch_streak_resting_until = None
            self.watch_streak_round_baseline = self.__watch_streak_minutes_locked()
            self.watch_streak_missing = True
            self.watch_streak_check_due = True
            return broadcast_id, self.watch_streak_round, new_series

    def __watch_streak_unreported_locked(self, broadcast_id):
        return (
            self.watch_streak_missing is True
            and self.watch_streak_missed_reported is not True
            and (self.watch_streak_broadcast_id or self.broadcast_id) == broadcast_id
        )

    def __missed_watch_streak_snapshot_locked(self):
        return (
            self.watch_streak_broadcast_id or self.broadcast_id,
            self.minute_watched or 0,
            self.__watch_streak_round_minutes_locked(),
            self.watch_streak_final_checks or 0,
        )

    def watch_streak_minutes(self):
        """Minutes that count toward watch_streak_max_minutes, over all of
        the broadcast's rounds."""
        with _WATCH_STREAK_LOCK:
            return self.__watch_streak_minutes_locked()

    def __watch_streak_round_minutes_locked(self):
        return self.__watch_streak_minutes_locked() - self.watch_streak_round_baseline

    def __watch_streak_minutes_locked(self):
        # Includes the slot time since the last cycle, which hold_watch_slot()
        # adds only after the cap is checked: a slow cycle would otherwise
        # keep a capped channel prioritized for one more cycle.
        slot_minutes = self.watch_slot_minutes or 0
        if self.__watch_slot_timestamp != 0:
            elapsed = max(time.monotonic() - self.__watch_slot_timestamp, 0)
            slot_minutes += round(elapsed / 60, 5)
        return max(self.minute_watched or 0, slot_minutes)

    def hold_watch_slot(self):
        """Count time in a watch slot; called each cycle the stream has one.

        Elapsed time in full, unlike minute_watched: a slow cycle still held
        the slot for all of it. Measured on the monotonic clock, so a wall
        clock correction can't add or remove slot time.
        """
        with _WATCH_STREAK_LOCK:
            if self.__timers_stopped:
                return
            now = time.monotonic()
            self.__count_watch_slot_step(now)
            self.__watch_slot_timestamp = now

    def __count_watch_slot_step(self, now):
        if self.__watch_slot_timestamp != 0:
            elapsed = max(now - self.__watch_slot_timestamp, 0)
            self.watch_slot_minutes += round(elapsed / 60, 5)

    def stop_watch_timers(self):
        """Pause the watch timers until the stream is back online: called
        when it goes offline. A minute-watched reply or a watch cycle still
        in flight then can't restart them, and the offline time is never
        counted."""
        with _WATCH_STREAK_LOCK:
            self.__pause_locked()
            self.__timers_stopped = True
        self.__break_watch_credit_chain()

    def pause_minute_watched(self):
        """Stop counting: the stream is out of a watch slot.

        The time from the last successful post (and the last cycle in the
        slot) until the slot was lost was still watched, so it is counted
        first. Otherwise a channel that only gets single-cycle slots would
        never count any time at all.

        The unpaid watch time (record_accepted_watch) counts the same way:
        the time up to the loss of the slot, none of the time out of it.
        """
        with _WATCH_STREAK_LOCK:
            self.__pause_locked()
        self.__break_watch_credit_chain()

    def __pause_locked(self):
        self.__count_minute_watched_step(time.monotonic())
        self.__minute_watched_timestamp = 0
        self.__count_watch_slot_step(time.monotonic())
        self.__watch_slot_timestamp = 0

    def update_minute_watched(self, broadcast_id=_ANY_BROADCAST):
        """Count a successful minute-watched post.

        broadcast_id is the broadcast the streak state belonged to when the
        post went out: a reply that arrives after the state was reset for
        the next broadcast is not that broadcast's watch time.
        """
        # Under the lock the per-broadcast reset takes, so a step measured on
        # one broadcast can't be added to the next broadcast's fresh count.
        # On the monotonic clock, like the slot time: a wall clock correction
        # can't add or remove watched time.
        with _WATCH_STREAK_LOCK:
            if self.__timers_stopped or (
                broadcast_id is not _ANY_BROADCAST
                and broadcast_id != self.watch_streak_broadcast_id
            ):
                return
            now = time.monotonic()
            self.__count_minute_watched_step(now)
            self.__minute_watched_timestamp = now

    def __count_minute_watched_step(self, now):
        if self.__minute_watched_timestamp != 0:
            self.minute_watched += self.__step_minutes(
                now, self.__minute_watched_timestamp
            )

    @staticmethod
    def __step_minutes(now, since):
        elapsed = min(max(now - since, 0), MINUTE_WATCHED_MAX_STEP_SECONDS)
        return round(elapsed / 60, 5)

    def record_accepted_watch(self, broadcast_id, now=None):
        """Count an accepted minute-watched post toward the unpaid watch
        time: the time since the previous accepted post, at most
        MINUTE_WATCHED_MAX_STEP_SECONDS, and nothing for the first post on
        a broadcast or after the stream lost its watch slot or went offline.

        broadcast_id is the broadcast the post named; another broadcast than
        the last one starts the count over and may warn again.

        Returns take_watch_credit_warning()'s answer, taken in the same
        locked step, so two posts can never both warn.

        A reply that arrives after stop_watch_timers() (the stream went
        offline) counts nothing and leaves the chain broken, so the first
        post after the stream is back online adds nothing for the time
        offline either.
        """
        if now is None:
            now = time.monotonic()
        # Inside the lock stop_watch_timers() sets the flag under, so a
        # reply can't restart the chain between the stop and its break.
        with _WATCH_STREAK_LOCK, _WATCH_CREDIT_LOCK:
            if self.__timers_stopped:
                return None
            if broadcast_id != self.watch_credit_broadcast_id:
                self.__reset_watch_credit_locked(broadcast_id)
            elif self.__watch_credit_accepted_at is not None:
                self.__add_unpaid_locked(now - self.__watch_credit_accepted_at)
            self.__watch_credit_accepted_at = now
            return self.__take_watch_credit_warning_locked()

    def take_watch_credit_warning(self):
        """The unpaid seconds of a broadcast whose unpaid watch time reached
        WATCH_CREDIT_CHECK_MINUTES and hasn't been warned about yet (taken
        now, once per broadcast), otherwise None.

        Every addition to the unpaid time checks the limit (an accepted
        post, a lost slot, going offline), and a warning due stays due
        through a new broadcast until it is taken, so the minute watcher
        taking it for every stream each cycle never misses one."""
        with _WATCH_CREDIT_LOCK:
            return self.__take_watch_credit_warning_locked()

    def __take_watch_credit_warning_locked(self):
        due = self.watch_credit_warning_due
        self.watch_credit_warning_due = None
        return due

    def __add_unpaid_locked(self, seconds):
        # The one place unpaid time grows: at most one step, and the
        # broadcast's warning becomes due as it reaches the limit.
        self.watch_credit_unpaid_seconds += min(
            max(seconds, 0), MINUTE_WATCHED_MAX_STEP_SECONDS
        )
        if (
            self.watch_credit_warned is False
            and self.watch_credit_unpaid_seconds >= WATCH_CREDIT_CHECK_MINUTES * 60
        ):
            self.watch_credit_warned = True
            self.watch_credit_warning_due = self.watch_credit_unpaid_seconds

    def note_watch_payout(self):
        """Twitch paid WATCH or WATCH_STREAK points: the watched time so far
        was credited.

        Zeroing on a payout that arrives late (or a second copy of one)
        also drops the time accrued since Twitch sent it, which only
        delays a warning by that delivery delay: everything before the
        send was paid.

        A warning that is due but not taken yet is dropped too: the payout
        shows Twitch still credits this path, which is what the warning
        would deny. This broadcast may then warn later if payouts stop
        again."""
        with _WATCH_CREDIT_LOCK:
            self.watch_credit_unpaid_seconds = 0
            if self.watch_credit_warning_due is not None:
                self.watch_credit_warning_due = None
                self.watch_credit_warned = False

    def __break_watch_credit_chain(self):
        # Like the minute counter on a pause: the time from the last
        # accepted post until the slot was lost (or the stream went offline)
        # was still watched, so it counts, at most one step. Otherwise a
        # channel that only gets single-cycle slots never adds any time.
        # The next accepted post adds nothing for the time before it.
        now = time.monotonic()
        with _WATCH_CREDIT_LOCK:
            if self.__watch_credit_accepted_at is not None:
                self.__add_unpaid_locked(now - self.__watch_credit_accepted_at)
            self.__watch_credit_accepted_at = None

    def __reset_watch_credit_locked(self, broadcast_id):
        # watch_credit_warning_due is kept: it is the last broadcast's.
        self.watch_credit_broadcast_id = broadcast_id
        self.watch_credit_unpaid_seconds = 0
        self.watch_credit_warned = False
        self.__watch_credit_accepted_at = None
