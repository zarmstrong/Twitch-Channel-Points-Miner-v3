"""The drop report: the Drops data rows (``drops_by_category.json``), the
in-memory report they come from (``drop_report_state``), ``now_watching.json``,
and the History journal records of claimed and awarded drops.

``DropReport`` moved here from ``Twitch``. The Twitch state it reads and
writes, and the Twitch calls it makes, go through ``DropReportHooks``; they
are the same objects and happen at the same points as before, so the lock
order and the order of side effects are unchanged. ``Twitch`` keeps thin
delegates with the old names, and builds a ``DropReport`` over itself per
call.
"""

import json
import logging
import os
import time
from datetime import timezone
from threading import Lock, RLock
from typing import Any, Callable

from TwitchChannelPointsMiner.classes.DropInventory import inventory_progress_errored
from TwitchChannelPointsMiner.classes.entities.RewardCampaign import is_repeat_drop_id
from TwitchChannelPointsMiner.classes.Settings import (
    DROPS_FILE_MUTEX,
    NOW_WATCHING_FILE_MUTEX,
    Settings,
)
from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION
from TwitchChannelPointsMiner.durable_files import (
    UNREADABLE_ERRORS,
    flush_to_disk,
    fsync_directory,
    log_set_aside,
    remove_temporary,
    require_shape,
    set_aside_unreadable,
)
from TwitchChannelPointsMiner.history import journal as history_journal

# Twitch's logger name: the file log prints it, and tests filter on it.
logger = logging.getLogger("TwitchChannelPointsMiner.classes.Twitch")

# Held across a read-modify-write of a report file, so two writers of the same
# file never lose each other's row. Only ever around the file: the in-memory
# report (drop_report_state) is under analytics_mutex, which is never held
# across disk I/O, so a stalled write keeps no reader of that report waiting.
_DROPS_REPORT_FILE_FALLBACK_LOCK = RLock()
_NOW_WATCHING_FILE_FALLBACK_LOCK = Lock()


def _drops_report_file_lock(twitch):
    # Defensive getattr: some tests build Twitch via __new__.
    return (
        getattr(twitch, "drops_report_file_lock", None)
        or _DROPS_REPORT_FILE_FALLBACK_LOCK
    )


def _now_watching_file_lock(twitch):
    # Same defensive getattr as above.
    return (
        getattr(twitch, "now_watching_file_lock", None)
        or _NOW_WATCHING_FILE_FALLBACK_LOCK
    )


def _read_drops_report_file(analytics_file):
    """The saved Drops data, or ``{}`` when there is none. Called with the
    report file's lock held.

    A file that can't be read (empty, cut short or not UTF-8, as an unclean
    shutdown can leave it, #608; or JSON that isn't an object whose
    ``drops``, when present, is a list, #645) is moved aside, under
    ``DROPS_FILE_MUTEX`` like every other move of the file, and the caller
    goes on from ``{}``. An ``OSError`` propagates. An item of ``drops`` that
    isn't an object doesn't make the file unreadable: the callers skip it and
    write it back, so the rows beside it are kept."""
    if not os.path.isfile(analytics_file):
        return {}
    with open(analytics_file, "rb") as current:
        raw = current.read()
    try:
        data = json.loads(raw.decode("utf-8"))
        require_shape(data, ("drops",))
        return data
    except UNREADABLE_ERRORS as error:
        with DROPS_FILE_MUTEX:
            aside = set_aside_unreadable(analytics_file)
        log_set_aside(logger, analytics_file, aside, error)
        return {}


def _keep_confirmed_row(previous, row):
    """The row to store for a write of `row` over `previous`. A row the miner
    marked captured on Twitch's confirmation (captured_on_confirmation; see
    Twitch.__finish_confirmed_drop_rows) is kept over a later write of its
    drop as anything but captured, e.g. an unclaimed Inventory snapshot from
    before the claim after a restart. Over a later captured write it keeps
    that marker and its full minutes: an Inventory answer can lag behind
    with fewer minutes on a claimed drop, and nothing may come to finish it
    again once its campaign is gone. Nor is it marked failed: such a write
    after the drop's end says it expired short of its minutes."""
    if not (
        isinstance(previous, dict)
        and previous.get("captured_on_confirmation") is True
        and previous.get("status") == "captured"
        and isinstance(row, dict)
    ):
        return row
    if row.get("status") != "captured":
        return dict(previous)
    kept: dict[str, Any] = dict(row)
    kept["captured_on_confirmation"] = True
    kept["failed_to_achieve"] = False
    for field in ("current_minutes_watched", "percentage_progress"):
        kept[field] = max(row.get(field) or 0, previous.get(field) or 0)
    return kept


def _exact_twitch_time(value):
    """A drop's start or end as Twitch writes it, to the microsecond (the
    first format Twitch.__parse_twitch_datetime reads); None when the drop
    has none."""
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if value is not None else None


class DropReportHooks:
    """The Twitch state and calls the drop report uses.

    ``state`` is the object whose attributes the report reads and writes. In
    production it is the ``Twitch`` instance itself:

    - ``analytics_mutex``: guards the in-memory report;
    - ``drop_report_state``: the in-memory report, rows by identity key;
    - ``drop_report_captured_keys``: the keys of rows kept over a later write
      of another status (read with getattr, created when missing);
    - ``track_drop_item_art``: whether rows and records carry item art;
    - ``drops_report_file_lock`` / ``now_watching_file_lock``: the report
      file locks, read by ``_drops_report_file_lock`` /
      ``_now_watching_file_lock`` (module fallbacks when missing).

    The callables, and the ``Twitch`` method each one is in production:

    - ``watch_reason``: ``Twitch._watch_reason``;
    - ``reward_row_awaits_claim``: ``Twitch.__reward_row_awaits_claim``;
    - ``is_watch_reward_drop``: ``Twitch.__is_watch_reward_drop``;
    - ``restore_captured_drops``: ``Twitch.restore_captured_drops``. Side
      effects: it records the snapshot's captured drops as finished;
    - ``log_drop_check``: ``Twitch.__log_drop_check``. Side effects: it logs;
    - ``parse_twitch_datetime``: ``Twitch.__parse_twitch_datetime``;
    - ``utc_now``: the clock the ``failed_to_achieve`` check reads. In
      production it is ``Twitch.py``'s module-level ``utc_now``, looked up each
      time a delegate builds the hooks, so a test that patches
      ``twitch_module.utc_now`` also fixes this clock.
    """

    __slots__ = (
        "state",
        "watch_reason",
        "reward_row_awaits_claim",
        "is_watch_reward_drop",
        "restore_captured_drops",
        "log_drop_check",
        "parse_twitch_datetime",
        "utc_now",
    )

    def __init__(
        self,
        *,
        state: Any,
        watch_reason: Callable[..., Any],
        reward_row_awaits_claim: Callable[..., Any],
        is_watch_reward_drop: Callable[..., Any],
        restore_captured_drops: Callable[..., Any],
        log_drop_check: Callable[..., Any],
        parse_twitch_datetime: Callable[..., Any],
        utc_now: Callable[[], Any],
    ) -> None:
        self.state = state
        self.watch_reason = watch_reason
        self.reward_row_awaits_claim = reward_row_awaits_claim
        self.is_watch_reward_drop = is_watch_reward_drop
        self.restore_captured_drops = restore_captured_drops
        self.log_drop_check = log_drop_check
        self.parse_twitch_datetime = parse_twitch_datetime
        self.utc_now = utc_now


class DropReport:
    """Writes and restores the drop report through ``DropReportHooks``."""

    __slots__ = ("_hooks", "_state")

    def __init__(self, hooks: DropReportHooks) -> None:
        self._hooks = hooks
        self._state = hooks.state

    @staticmethod
    def drop_report_identity_key(entry):
        # Mirrors the dedup key in assets/script.js (dashboard rendering): the
        # same drop_id can be recorded under different item_name values across
        # its lifecycle (a friendly display name while actively watched vs. a
        # shorter internal name from the periodic full-inventory sync), so a
        # composite key including item_name let a completed drop's "captured"
        # snapshot land under a different key than its earlier "in_progress"
        # snapshot - leaving a stale ghost row that never collapsed. Key on
        # drop_id alone when available; fall back to the old composite key
        # only when drop_id itself is missing.
        drop_id = str(entry.get("drop_id") or "")
        category = str(entry.get("category") or "") or "unknown"
        if drop_id:
            return "|".join(["id", drop_id, category])
        return "|".join(
            [
                "",
                str(entry.get("item_art_url") or ""),
                str(entry.get("item_name") or "") or "unknown",
                str(entry.get("campaign") or "") or "unknown",
                category,
            ]
        )

    def save_now_watching_analytics(
        self,
        streamers_snapshot,
        streamers_watching,
        streamer_source,
        streak_selected_indexes=None,
    ):
        if getattr(Settings, "enable_analytics", False) is not True:
            return

        entries = []
        for index in streamers_watching:
            streamer = streamers_snapshot[index]
            reason = self._hooks.watch_reason(
                streamer, index, streamer_source, streak_selected_indexes
            )

            game = streamer.stream.game or {}
            game_name = (game.get("displayName") or game.get("name")) if game else None

            entries.append(
                {
                    "username": streamer.username,
                    "reason": reason,
                    "game": game_name,
                    "channel_points": streamer.channel_points,
                }
            )

        analytics_file = os.path.join(Settings.analytics_path, "now_watching.json")
        temp_file = analytics_file + ".temp"

        with _now_watching_file_lock(self._state):
            # Only the dashboard reads this file, and the next watch cycle
            # rewrites it, so it isn't fsynced: the minute watcher saves it
            # before it starts the stream polls and minute-watched events,
            # and a slow disk flush must not hold those up. An unreadable
            # copy left by a crash reads as empty and is never migrated.
            # For the same reason a failed save (a full or failing disk) is
            # logged rather than aborting the cycle.
            try:
                with open(temp_file, "w", encoding="utf-8") as temp_handle:
                    json.dump(entries, temp_handle, indent=4)
                # The dashboard reads the file under this lock: on Windows
                # the replace fails while another handle has it open.
                with NOW_WATCHING_FILE_MUTEX:
                    os.replace(temp_file, analytics_file)
            except OSError as error:
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
                logger.warning(
                    f"Unable to save the dashboard's Now Watching file "
                    f"{analytics_file}: {error}",
                    extra={"emoji": ":warning:"},
                )

    @staticmethod
    def __drop_report_category(
        campaign, campaign_name_override=None, category_name_override=None
    ):
        """``(category, campaign name)`` a drop is reported under: the
        dashboard's Drops data and History's drops use the same category, so
        History can tell which of its claims the Drops data already holds."""
        category_name = category_name_override or "Unknown"
        campaign_name = campaign_name_override
        if campaign is not None:
            campaign_name = campaign_name or campaign.name
            game = campaign.game or {}
            category_name = (
                category_name_override
                or game.get("displayName")
                or game.get("name")
                or "Unknown"
            )
        return category_name, campaign_name

    def journal_drop_claim(
        self,
        drop,
        variants,
        campaign=None,
        campaign_name_override=None,
        category_name_override=None,
        campaign_id=None,
        already_claimed=False,
    ):
        """Write a claim Twitch accepted to History's journal; never raises."""
        try:
            category_name, campaign_name = self.__drop_report_category(
                campaign, campaign_name_override, category_name_override
            )
            image = None
            if getattr(self._state, "track_drop_item_art", False) is True:
                image = next(
                    (
                        variant.get("item_art_url")
                        for variant in variants
                        if variant.get("item_art_url")
                    ),
                    None,
                ) or getattr(drop, "item_art_url", None)
            # Every reward the drop gives: the Drops tab shows a quest as one
            # row (see __drop_variant_entries_from_drop), but it may give
            # several.
            benefits = [
                (edge.get("benefit") or {}).get("name")
                for edge in getattr(drop, "benefit_edges", None) or []
                if isinstance(edge, dict) and isinstance(edge.get("benefit"), dict)
            ]
            if not any(benefits):
                benefits = [variant.get("benefit") for variant in variants] or [
                    getattr(drop, "benefit", None)
                ]
            history_journal.JOURNAL.record_drop(
                drop.id,
                f"{drop.drop_instance_id}|{drop.id}",
                name=getattr(drop, "name", None),
                benefits=benefits,
                campaign=campaign_name,
                campaign_id=str(campaign_id) if campaign_id else None,
                game=category_name,
                quest=self._hooks.is_watch_reward_drop(drop.id),
                minutes_required=getattr(drop, "minutes_required", None),
                image=image,
                already_claimed=already_claimed,
            )
        except Exception:
            logger.debug("Unable to journal a drop claim", exc_info=True)

    def save_drop_claim_analytics(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        status="captured",
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        item_name_override=None,
        benefit_override=None,
        item_art_url_override=None,
    ):
        category_name, campaign_name = self.__drop_report_category(
            campaign, campaign_name_override, category_name_override
        )

        # Ignore uncategorized drop entries to keep category views clean.
        if category_name == "Unknown":
            return

        payload = {
            "x": round(time.time() * 1000),
            "datetime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "category": category_name,
            "campaign": campaign_name,
            "item_name": item_name_override or drop.name,
            "benefit": benefit_override or drop.benefit,
            "streamer": streamer_username,
            "drop_id": drop.id,
            "status": status_override or status,
            "current_minutes_watched": min(
                drop.current_minutes_watched, drop.minutes_required
            ),
            "minutes_required": drop.minutes_required,
            "percentage_progress": min(100, drop.percentage_progress),
            # The drop's window, in Twitch's time: the reconcile of awarded
            # rewards (reconcile_awarded_game_event_drops) only takes an
            # award made inside it as the drop's. To the microsecond, so an
            # award made just before the start or just after the end isn't
            # let in, nor one in the end's last second left out
            # (drop_end_at, which other readers match on, stays cut to the
            # second).
            "drop_start_at": _exact_twitch_time(getattr(drop, "start_at", None)),
            "drop_end_at_exact": _exact_twitch_time(getattr(drop, "end_at", None)),
            "drop_end_at": (
                drop.end_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                if getattr(drop, "end_at", None) is not None
                else None
            ),
            "failed_to_achieve": (
                # Reported failed with its minutes in: the subscription it
                # also needed was not made by its deadline.
                status_override == "failed"
                or (
                    status != "captured"
                    and getattr(drop, "end_at", None) is not None
                    and self._hooks.utc_now() > drop.end_at
                    and drop.current_minutes_watched < drop.minutes_required
                )
            ),
            "item_art_url": (
                item_art_url_override
                if item_art_url_override is not None
                and self._state.track_drop_item_art is True
                else (
                    drop.item_art_url
                    if self._state.track_drop_item_art is True
                    else None
                )
            ),
        }
        # A stored reward campaign's drop with its minutes in can still wait
        # for its claim, possibly for a game account link: the row says so,
        # and restore_captured_drops does not save it across restarts. The
        # payload replaces the whole row, so a row written once the drop is
        # claimed or its claim accepted has no marker.
        if payload["status"] == "captured" and self._hooks.reward_row_awaits_claim(
            drop.id,
            getattr(drop, "is_claimed", None),
            getattr(drop, "drop_instance_id", None),
        ):
            payload["awaiting_claim"] = True

        report_key = self.drop_report_identity_key(payload)
        with self._state.analytics_mutex:
            stored = self._state.drop_report_state.get(report_key)
            captured_keys = getattr(self._state, "drop_report_captured_keys", None)
            if captured_keys is None:
                captured_keys = self._state.drop_report_captured_keys = set()
            # A row confirmed captured in this session is never put back to
            # in progress or failed. It is confirmed once Twitch accepted the
            # claim (the claim path, the one caller whose own status is
            # captured) or a record showed the reward earned, and a write of
            # the drop as anything else after that is from an older copy: a
            # game drop is not a quest, so __reward_snapshot_is_stale lets the
            # minute watcher's copy of it through after its claim. The file
            # write below takes the row from here, so the file keeps captured
            # too. A progress snapshot reads as captured once its minutes are
            # in (status_override), before any claim: that row is not
            # confirmed, and a claim that never goes through leaves the drop
            # to be reported failed.
            # Within a session no new instance of the drop comes under the
            # same key: a claimed drop is done for the session
            # (accepted_drop_ids only grows), a repeat earned is followed by
            # one with a higher number (see __keep_repeat_drop_ids), and a
            # quest window that starts over was never earned (see
            # __forget_snapshots_of_restarted_drops). A captured row restored
            # from an earlier session (restore_drop_report_state) is kept the
            # same way, unless it is a quest repeat's (repeat numbers can
            # start over after a restart when nothing was saved for the
            # group, so a new repeat can come under the key of one captured
            # before it) or still awaits its claim.
            if stored is None and report_key in (
                getattr(self._state, "drop_report_file_only_captured_keys", None) or ()
            ):
                # A row only the file holds, written in an earlier run, of a
                # drop Twitch has confirmed earned (see
                # Twitch.__finish_confirmed_drop_rows): kept in the file
                # whatever this write says, and left out of memory, which the
                # session and daily reports count as this session's progress.
                return
            if payload["status"] == "captured":
                payload = _keep_confirmed_row(stored, payload)
                self._state.drop_report_state[report_key] = payload.copy()
                if status == "captured" and status_override is None:
                    captured_keys.add(report_key)
            elif not (
                isinstance(stored, dict)
                and stored.get("status") == "captured"
                and report_key in captured_keys
            ):
                self._state.drop_report_state[report_key] = payload.copy()

        if Settings.enable_analytics is not True:
            return

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        temp_file = analytics_file + ".temp"

        # Not under analytics_mutex: that would keep the in-memory report's
        # readers waiting on the disk.
        with _drops_report_file_lock(self._state):
            # The drop's row as the in-memory report holds it now, not this
            # call's: another write of the drop can be stored after this one
            # and reach the file first, and a quest's earned row can have
            # been finished in memory meanwhile. Either way the file keeps
            # what the report holds.
            with self._state.analytics_mutex:
                stored = self._state.drop_report_state.get(report_key)
                row = stored.copy() if isinstance(stored, dict) else payload
            # Read before the temporary file is opened, so a read that fails
            # leaves no temporary file behind.
            data = _read_drops_report_file(analytics_file)

            if "drops" not in data:
                data["drops"] = []
            data["version"] = ANALYTICS_DATA_VERSION

            # One row per drop, each where the drop's first row was.
            compacted: dict[Any, Any] = {}
            for index, item in enumerate(data["drops"]):
                if not isinstance(item, dict):
                    # Not a row: kept as it is, under a key of its own.
                    compacted[("item", index)] = item
                    continue
                identity_key = self.drop_report_identity_key(item)
                previous = compacted.get(identity_key)
                if previous is None or (item.get("x") or 0) >= (previous.get("x") or 0):
                    compacted[identity_key] = item

            # In the place of the drop's saved row, or last when it has none.
            # A row confirmed in an earlier run, which memory doesn't hold,
            # is kept as _keep_confirmed_row says.
            row = _keep_confirmed_row(compacted.get(report_key), row)
            compacted[report_key] = row
            data["drops"] = list(compacted.values())

            try:
                with open(temp_file, "w", encoding="utf-8") as temp_handle:
                    json.dump(data, temp_handle, indent=4)
                    flush_to_disk(temp_handle)

                with DROPS_FILE_MUTEX:
                    os.replace(temp_file, analytics_file)
            except OSError:
                # The caller's retry rewrites the file; no temporary file
                # is left behind meanwhile.
                remove_temporary(temp_file)
                raise
            fsync_directory(os.path.dirname(analytics_file))

    def drop_report_snapshot(self):
        """Return the latest structured drop state tracked by this session."""
        with self._state.analytics_mutex:
            return {
                tracking_key: payload.copy()
                for tracking_key, payload in self._state.drop_report_state.items()
            }

    @staticmethod
    def __restored_row_is_kept(payload):
        """Whether a restored row is kept over a later write of its drop as
        anything but captured, like a row captured in this session (see
        restore_drop_report_state)."""
        drop_id = payload.get("drop_id")
        return (
            payload.get("status") == "captured"
            and payload.get("awaiting_claim") is not True
            and drop_id not in [None, ""]
            and not is_repeat_drop_id(drop_id)
        )

    def rekey_drop_report_snapshot(self, snapshot):
        """A copy of a saved drop report with each row of a drop under the
        key this session writes the drop under (__drop_report_identity_key).

        Older versions keyed rows differently, so a saved report can hold a
        drop under a key no write of it reaches now, or hold the same drop
        under two keys. A row without a drop_id keeps its saved key, and
        anything but a dict is left out. The snapshot is not changed.

        The rows that come under one key are replayed in the order they were
        written (their "x", oldest first; a row without a numeric "x" counts
        as oldest, and rows written at the same time keep the snapshot's
        order), with the rule __save_drop_claim_analytics applies to a
        restored row: a captured row always replaces the one before it, and
        any other row replaces it unless that row is one
        restore_drop_report_state keeps (captured, not awaiting its claim,
        not a quest repeat). So such a captured row stays over a newer row
        in progress or failed, which is how a stale write left the drop
        under two keys (#483, #500); otherwise, as among captured rows, the
        newer row is kept."""
        if not isinstance(snapshot, dict):
            return {}

        def written_at(row):
            x = row[1].get("x")
            if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x:
                return float("-inf")
            return x

        rows = []
        for tracking_key, payload in snapshot.items():
            if not isinstance(payload, dict):
                continue
            if str(payload.get("drop_id") or ""):
                tracking_key = self.drop_report_identity_key(payload)
            rows.append((tracking_key, payload))

        kept: dict[Any, Any] = {}
        for tracking_key, payload in sorted(rows, key=written_at):
            current = kept.get(tracking_key)
            if (
                current is None
                or payload.get("status") == "captured"
                or not self.__restored_row_is_kept(current)
            ):
                kept[tracking_key] = payload
        # In the snapshot's order, each drop where its first row was.
        return {
            tracking_key: kept[tracking_key].copy()
            for tracking_key in dict.fromkeys(key for key, _ in rows)
        }

    def restore_drop_report_state(self, snapshot):
        """Seed the drop state from a previous session without overriding
        newer entries.

        The snapshot's rows are first put under the keys this session
        writes their drops under (rekey_drop_report_snapshot): a row kept
        under an older version's key would sit next to the drop's next
        write instead of being replaced or kept over it (#500). Where the
        snapshot held a drop under several keys, that picks the row its
        writes would have left.

        A captured row this session has none of its own for is kept like
        one captured in this session: a later write of the drop
        as anything else is from an older copy, such as a stale startup
        inventory, and saved it would make the next restart forget the drop
        is finished. A quest repeat's row is not kept, since repeat numbers
        can start over after a restart when nothing was saved for the group
        (see __keep_repeat_drop_ids) and a new repeat can come under its
        key, nor is a row still awaiting its claim, which is finished for this
        session only (a listing that shows the claim settled keeps it, see
        __finish_earned_reward_rows)."""
        if not isinstance(snapshot, dict):
            return
        rekeyed = self.rekey_drop_report_snapshot(snapshot)
        with self._state.analytics_mutex:
            captured_keys = getattr(self._state, "drop_report_captured_keys", None)
            if captured_keys is None:
                captured_keys = self._state.drop_report_captured_keys = set()
            for tracking_key, payload in rekeyed.items():
                if tracking_key in self._state.drop_report_state:
                    continue
                self._state.drop_report_state[tracking_key] = payload
                if self.__restored_row_is_kept(payload):
                    captured_keys.add(tracking_key)
        # A captured row means the drop needed no more watch time when the
        # previous session saved it, which matters once Twitch's inventory no
        # longer lists its campaign. Given the snapshot as saved, as the miner
        # gives it too: it reads the rows only, not their keys.
        self._hooks.restore_captured_drops(snapshot)

    def reconcile_awarded_game_event_drops(self, inventory):
        if Settings.enable_analytics is not True:
            return 0

        if not isinstance(inventory, dict):
            return 0

        rewards = inventory.get("gameEventDrops") or []
        if not isinstance(rewards, list) or rewards == []:
            return 0

        if not any(
            isinstance(reward, dict)
            and reward.get("lastAwardedAt") not in [None, ""]
            and reward.get("name") not in [None, ""]
            for reward in rewards
        ):
            return 0

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return 0

        listed_drop_ids = self.__inventory_drop_ids(
            inventory, inventory_progress_errored(inventory)
        )
        if listed_drop_ids is None:
            # Which drops the inventory still lists isn't known (a partial
            # answer), so an award can't be told from a listed drop's.
            self._hooks.log_drop_check(
                "not reconciling awarded gameEventDrops: the inventory's"
                " campaigns in progress couldn't be read in full",
                level=logging.DEBUG,
            )
            return 0

        temp_file = analytics_file + ".temp"
        now_ms = round(time.time() * 1000)
        now_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        updated = 0
        # Copies of the rows marked captured, for History once they are saved.
        journalled = []

        # Only the file is changed, as before #392, so analytics_mutex isn't
        # needed. The in-memory row is left as it was: the reward is matched
        # by its name (see __award_can_finish_row), and an award of it for
        # another drop would show in the session and daily reports, which
        # read memory, as minutes the drop was never watched. So this is the one
        # writer whose row the file can hold and memory not, until the
        # drop's next write puts memory's row back in the file, and the
        # next inventory scrape reconciles it again.
        with _drops_report_file_lock(self._state):
            data = _read_drops_report_file(analytics_file)

            drops = data.get("drops")
            if not isinstance(drops, list):
                drops = []

            for item in drops:
                if not isinstance(item, dict):
                    continue
                if item.get("status") == "captured":
                    continue
                if not self.__award_can_finish_row(rewards, item, listed_drop_ids):
                    continue

                item["status"] = "captured"
                item["failed_to_achieve"] = False
                item["x"] = now_ms
                item["datetime"] = now_dt

                minutes_required = item.get("minutes_required") or 0
                current_minutes = item.get("current_minutes_watched") or 0
                item["current_minutes_watched"] = max(current_minutes, minutes_required)

                percentage_progress = item.get("percentage_progress") or 0
                item["percentage_progress"] = max(percentage_progress, 100)
                updated += 1
                journalled.append(dict(item))

            data["drops"] = drops
            data["version"] = ANALYTICS_DATA_VERSION

            try:
                with open(temp_file, "w", encoding="utf-8") as temp_handle:
                    json.dump(data, temp_handle, indent=4)
                    flush_to_disk(temp_handle)

                with DROPS_FILE_MUTEX:
                    os.replace(temp_file, analytics_file)
            except OSError:
                # The caller's retry rewrites the file; no temporary file
                # is left behind meanwhile.
                remove_temporary(temp_file)
                raise
            fsync_directory(os.path.dirname(analytics_file))

        # Outside the file lock, and only once the file was saved.
        self.__journal_awarded_game_event_drops(rewards, journalled, drops)

        if updated > 0:
            self._hooks.log_drop_check(
                f"reconciled {updated} analytics entries from awarded gameEventDrops"
            )

        return updated

    def __journal_awarded_game_event_drops(self, rewards, items, rows):
        """Write to History's journal the rewards Twitch awarded without a
        claim (the inventory's gameEventDrops), one record per report row
        __reconcile_awarded_game_event_drops marked captured and saved.

        History records only what that reconcile marks captured, so nothing
        is recorded while analytics is off or drops_by_category.json is
        missing (it returns before marking anything).  A row is recorded
        only in the pass that marks it captured: one already captured (by
        an older version, or while the journal wasn't running) is skipped
        by the reconcile and never recorded here; only the one-time Drops
        data import (history/backfill.py) can count it.  The claim key is the
        reward and when it was awarded, so an award reported again (another
        inventory pass, a restart, its row reconciled again after memory's
        row overwrote the file) counts once, and a new award of the same
        reward counts as a new claim.

        An award names only its reward, and the reconcile matches rows by
        that name (and image) within the drop's window, so an award can
        match a row of another drop, e.g. an earlier drop's row that memory
        put back in progress.  A
        captured row is recorded only when the award behind it is the one
        award it can be (see __game_event_award_candidates), and that award
        can be no other drop's: no other row in the file (``rows``, all the
        rows just saved, captured ones too) could be it.  Otherwise the first
        row recorded would take the award's claim key, and History would
        count the award for the wrong drop and never for its own.  A row
        captured in an earlier pass counts too, as memory can put only one
        of the drops' rows back in progress.  Never raises."""
        try:
            resolved = []
            for item in items:
                try:
                    claim = self.__awarded_game_event_drop_claim(rewards, item)
                except Exception:
                    claim = None
                    logger.debug(
                        "Unable to read an awarded game event drop", exc_info=True
                    )
                if claim is not None:
                    resolved.append(claim)

            # Every drop each award recorded here could be, from every row
            # that could be it, also one that can't tell its own award.
            drops_by_award: dict[Any, set[Any]] = {
                claim["award"]: set() for claim in resolved
            }
            names = {claim["name"] for claim in resolved}
            for index, row in enumerate(rows if resolved else ()):
                if not isinstance(row, dict) or row.get("item_name") not in names:
                    continue
                try:
                    candidates = self.__game_event_award_candidates(rewards, row)
                except Exception:
                    continue
                drop_id = row.get("drop_id")
                drop_id = str(drop_id).strip() if drop_id not in [None, ""] else ""
                # A row without a drop ID is a drop of its own.
                drop = drop_id or ("row", index)
                for award in candidates:
                    if award in drops_by_award:
                        drops_by_award[award].add(drop)

            for claim in resolved:
                competing = drops_by_award[claim["award"]] | {claim["drop_id"]}
                if len(competing) > 1:
                    logger.debug(
                        "Not recording awarded game event drop"
                        f" {claim['name']!r} in History: the award matches"
                        f" {len(competing)} drops"
                    )
                    continue
                try:
                    history_journal.JOURNAL.record_drop(
                        claim["drop_id"],
                        claim["claim_key"],
                        name=claim["name"],
                        benefits=claim["benefits"],
                        campaign=claim["campaign"],
                        campaign_id=None,
                        game=claim["game"],
                        quest=claim["quest"],
                        minutes_required=claim["minutes_required"],
                        image=claim["image"],
                        already_claimed=False,
                        claimed_at=claim["claimed_at"],
                    )
                except Exception:
                    logger.debug(
                        "Unable to journal an awarded game event drop", exc_info=True
                    )
        except Exception:
            logger.debug(
                "Unable to journal the awarded game event drops", exc_info=True
            )

    def __game_event_award_candidates(self, rewards, item):
        """The awards a report row could be, as {(reward identity, award
        time): (reward, award time as a naive UTC datetime, or None when it
        can't be read)}: the awards (those with a lastAwardedAt) whose name
        is the row's item name; none when the row has an image and the
        awards have images but not the row's.  Of those, only the awards
        with the row's image and those without one are counted, so an award
        with another image isn't one the row could be.  An image that isn't
        a non-empty string (a malformed inventory or Drops data file) counts
        as none.  An award made
        outside the row's drop window can't be the drop's and is left out:
        after it ended (its drop_end_at_exact, else its drop_end_at), or
        before it started (its
        drop_start_at; lastAwardedAt is the reward's latest award, so one
        dated before the drop started was made for an earlier drop and the
        drop hasn't been awarded it since).  An award time that can't be
        read is kept.  The reconcile marks a row captured from these
        candidates too (see __award_can_finish_row)."""
        item_name = item.get("item_name")
        if item_name in [None, ""]:
            return {}
        named = [
            reward
            for reward in rewards
            if isinstance(reward, dict)
            and reward.get("lastAwardedAt") not in [None, ""]
            and reward.get("name") == item_name
        ]
        # An image that isn't a non-empty string (a malformed inventory or
        # Drops data file) counts as none, so it can't raise here.
        known_images = {
            image
            for image in (self.__image_url(reward.get("imageURL")) for reward in named)
            if image is not None
        }
        item_art_url = self.__image_url(item.get("item_art_url"))
        if item_art_url is not None and known_images:
            if item_art_url not in known_images:
                return {}
            named = [
                reward
                for reward in named
                if self.__image_url(reward.get("imageURL")) in [None, item_art_url]
            ]

        starts_at = self.__row_time(item, "drop_start_at")
        # To the microsecond where the row has it: drop_end_at is cut to the
        # second, which drops an award in the end's last second.
        ends_at = self.__row_time(item, "drop_end_at_exact") or self.__row_time(
            item, "drop_end_at"
        )
        candidates: dict[Any, Any] = {}
        for reward in named:
            awarded_at = self._hooks.parse_twitch_datetime(reward.get("lastAwardedAt"))
            if awarded_at is not None and ends_at is not None and awarded_at > ends_at:
                continue
            if (
                awarded_at is not None
                and starts_at is not None
                and awarded_at < starts_at
            ):
                continue
            when = (
                awarded_at.isoformat()
                if awarded_at is not None
                else str(reward.get("lastAwardedAt"))
            )
            candidates.setdefault(
                (self.__game_event_reward_identity(reward), when),
                (reward, awarded_at),
            )
        return candidates

    @staticmethod
    def __image_url(value):
        # An award's imageURL or a row's item_art_url, or None when it isn't
        # a non-empty string.
        return value if isinstance(value, str) and value != "" else None

    def __row_time(self, item, field):
        # A row's drop_start_at / drop_end_at as a naive UTC datetime, or
        # None when the row has none or it can't be read.
        value = item.get(field)
        return (
            self._hooks.parse_twitch_datetime(value) if isinstance(value, str) else None
        )

    @staticmethod
    def __inventory_drop_ids(inventory, progress_errored):
        """The IDs of the drops the inventory lists in its campaigns in
        progress (dropCampaignsInProgress[].timeBasedDrops[].id), or None
        when that list can't be read in full. A null list is none listed
        (how Twitch answers an account with no campaigns in progress) unless
        a GraphQL error may have nulled it (``progress_errored``, see
        inventory_progress_errored). A missing list, or an entry, its drops
        or a drop's ID that isn't what Twitch sends (an error nulls what it
        hits on a partial answer), also can't be read in full: the drop a
        row is of could be the one left out."""
        listed: set[str] = set()
        campaigns = inventory.get("dropCampaignsInProgress")
        if campaigns is None and "dropCampaignsInProgress" in inventory:
            return None if progress_errored else listed
        if not isinstance(campaigns, list):
            return None
        for campaign in campaigns:
            drops = (
                campaign.get("timeBasedDrops") if isinstance(campaign, dict) else None
            )
            if not isinstance(drops, list):
                return None
            for drop in drops:
                drop_id = drop.get("id") if isinstance(drop, dict) else None
                if not isinstance(drop_id, (str, int)) or isinstance(drop_id, bool):
                    return None
                drop_id = str(drop_id).strip()
                if not drop_id:
                    return None
                listed.add(drop_id)
        return listed

    def __award_can_finish_row(self, rewards, item, listed_drop_ids):
        """Whether an award lets the reconcile mark a report row captured
        (the caller has checked the inventory's campaigns in progress were
        read in full, see __inventory_drop_ids).

        Not for a drop the inventory lists in its campaigns in progress:
        that entry's own state (its minutes, isClaimed) is what the scrape
        wrote the row from, so an award, which names only its reward and
        not the drop, is never taken over it.  Otherwise the award must be
        one the row could be (__game_event_award_candidates: its name and
        image) with an award time that can be read and falls inside the
        drop's window.  A row without a drop_start_at it can read (written
        by a version before the field, or by a writer that doesn't know the
        drop's start) isn't marked: with no start, an earlier award of a
        reward of the same name, made for another drop before this one
        started, can't be told from the drop's own."""
        drop_id = item.get("drop_id")
        if isinstance(drop_id, (str, int)) and not isinstance(drop_id, bool):
            if str(drop_id).strip() in listed_drop_ids:
                return False
        if self.__row_time(item, "drop_start_at") is None:
            return False
        return any(
            awarded_at is not None
            for _, awarded_at in self.__game_event_award_candidates(
                rewards, item
            ).values()
        )

    @staticmethod
    def __game_event_reward_identity(reward):
        # The reward's ID, else its name and image, as get_drops_inventory
        # keys its cache of awarded rewards.
        reward_id = reward.get("id")
        if reward_id not in [None, ""]:
            return str(reward_id)
        return "|".join(
            [str(reward.get("name") or ""), str(reward.get("imageURL") or "")]
        )

    def __awarded_game_event_drop_claim(self, rewards, item):
        """What History records for a captured row: a dict of the record's
        fields, or None when the row has no drop ID, or it isn't exactly one
        award it can be (see __game_event_award_candidates) with an award
        time that can be read."""
        item_name = item.get("item_name")
        drop_id = item.get("drop_id")
        drop_id = str(drop_id).strip() if drop_id not in [None, ""] else ""
        if not drop_id:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                " its row has no drop id"
            )
            return None
        candidates = self.__game_event_award_candidates(rewards, item)
        if len(candidates) != 1:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                f" {len(candidates)} awards it can be"
            )
            return None
        award, (reward, awarded_at) = next(iter(candidates.items()))
        if awarded_at is None:
            logger.debug(
                f"Not recording awarded game event drop {item_name!r} in History:"
                " its award time can't be read"
            )
            return None
        awarded_at = awarded_at.replace(tzinfo=timezone.utc)
        claim_key = "|".join(
            [
                "game-event",
                self.__game_event_reward_identity(reward),
                # One form for the same instant however Twitch wrote it.
                awarded_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            ]
        )
        benefit = item.get("benefit")
        benefits = [
            benefit if isinstance(benefit, str) and benefit.strip() else reward["name"]
        ]
        try:
            quest = self._hooks.is_watch_reward_drop(drop_id)
        except Exception:
            quest = False
        image = None
        if getattr(self._state, "track_drop_item_art", False) is True:
            image = self.__image_url(reward.get("imageURL")) or self.__image_url(
                item.get("item_art_url")
            )
        # The drop's own ID: the History import and the Drops data import
        # count one claim per drop, so this merges with the drop's copy from
        # the Drops data and any claim of it, and it goes to the channel
        # noted for the drop.
        return {
            "award": award,
            "drop_id": drop_id,
            "claim_key": claim_key,
            "name": item_name,
            "benefits": benefits,
            "campaign": item.get("campaign"),
            "game": item.get("category"),
            "quest": quest,
            "minutes_required": item.get("minutes_required"),
            "image": image,
            "claimed_at": awarded_at.timestamp(),
        }
