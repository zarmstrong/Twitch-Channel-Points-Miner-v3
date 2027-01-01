"""The drops inventory: the account's Drops inventory read, the campaigns it and
the channel listings show completed (``completed_drop_campaigns``), and the
signatures of completed campaigns that badge and gist matching use.

``DropInventory`` moved here from ``Twitch``. The Twitch state it reads and
writes, and the Twitch calls it makes, go through ``DropInventoryHooks``; they
are the same objects and happen at the same points as before, so the lock
order and the order of side effects are unchanged. ``Twitch`` keeps thin
delegates with the old names, and builds a ``DropInventory`` over itself per
call.
"""

import copy
import logging
import time
from datetime import datetime, timedelta, timezone
from threading import Lock, local
from typing import Any, Callable, Iterator

from TwitchChannelPointsMiner.classes.DropBadgeCatalog import (
    completed_signature_matches,
)
from TwitchChannelPointsMiner.classes.entities.Campaign import CAMPAIGN_CLAIMED_KEY
from TwitchChannelPointsMiner.classes.gql.Errors import RetryError

# Twitch's logger name: the file log prints it, and tests filter on it.
logger = logging.getLogger("TwitchChannelPointsMiner.classes.Twitch")

# Minimum time between warnings about unrecognizable completed campaigns.
COMPLETED_BADGE_UNSIGNABLE_WARNING_SECONDS = 3600
# Guards the completed-campaign signature cache on Twitch objects built
# without __init__ (some tests use __new__), so no thread has to create a
# lock lazily and race another thread doing the same.
_COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK = Lock()


def _completed_badge_signature_lock(twitch):
    return (
        getattr(twitch, "completed_badge_campaign_signature_lock", None)
        or _COMPLETED_BADGE_SIGNATURE_FALLBACK_LOCK
    )


_drop_inventory_state = local()


def inventory_progress_errored(inventory):
    """Whether a GraphQL error may have nulled or cut this inventory's
    campaigns in progress (dropCampaignsInProgress): the answer of the last
    inventory read on this thread, when that read returned this very
    inventory, had an error on that list, inside it, on a parent path, or
    without a path. An inventory from anywhere else carries no error
    evidence (False). A null list without such an error is how Twitch
    answers an account with no campaigns in progress."""
    error_paths = (
        getattr(_drop_inventory_state, "error_paths", ())
        if getattr(_drop_inventory_state, "inventory", None) is inventory
        else ()
    )
    progress_path = ("currentUser", "inventory", "dropCampaignsInProgress")
    return any(
        progress_path[: len(path)] == path
        or path[: len(progress_path)] == progress_path
        or path[:1] == ("dropCampaignsInProgress",)
        for path in error_paths
    )


class DropInventoryHooks:
    """The Twitch state and calls the drops inventory uses.

    ``state`` is the object whose attributes the inventory code reads and
    writes. In production it is the ``Twitch`` instance itself:

    - ``gql``: sends the Inventory request;
    - ``awarded_game_event_drops``: the awarded rewards seen so far, by ID;
    - ``log_drop_checks``: whether the inventory summary is logged;
    - ``completed_drop_campaigns``: the completed campaign IDs, replaced and
      never changed in place;
    - ``completed_drop_campaigns_lock`` / ``inventory_completions_lock``: the
      locks of the same-named methods (read with getattr, created when
      missing). The first is taken inside the second;
    - ``listing_campaign_claims`` / ``listing_claims_pruned_order``: what the
      channel listings said of each campaign, and the newest request order
      among the pruned records (read with getattr);
    - ``accepted_drop_ids`` / ``restored_finished_drop_ids``: drops finished
      whatever the inventory says (read with getattr, never written);
    - ``watch_reward_campaigns``: the quest records, by campaign ID (read with
      getattr, never written);
    - ``completed_badge_campaign_signature_lock``: guards the signature
      fields below, read by ``_completed_badge_signature_lock`` (module
      fallback when missing);
    - ``completed_badge_campaign_signature_cache`` /
      ``completed_badge_campaign_signatures_by_id``: the known signatures of
      completed campaigns (read with getattr);
    - ``completed_badge_campaign_unsignable_count`` /
      ``completed_badge_campaign_unsignable_warned_at``: the last warning
      about completed campaigns without a signature (read with getattr).

    The callables, and the ``Twitch`` method each one is in production:

    - ``log_drop_check``: ``Twitch.__log_drop_check``. Side effects: it logs;
    - ``cache_drop_inventory_progress``:
      ``Twitch.__cache_drop_inventory_progress``. Side effects: it replaces
      the cached progress of the drops in progress;
    - ``reward_group_finished_ids``: ``Twitch.__reward_group_finished_ids``;
    - ``parse_twitch_datetime``: ``Twitch.__parse_twitch_datetime``;
    - ``reward_group_prune_grace_seconds``:
      ``Twitch.__reward_group_prune_grace_seconds``;
    - ``slugify``: ``Twitch.__slugify``;
    - ``utc_now``: the clock ``remember_claimed_listed_campaigns`` reads. In
      production it is ``Twitch.py``'s module-level ``utc_now``, looked up each
      time a delegate builds the hooks, so a test that patches
      ``twitch_module.utc_now`` also fixes this clock.

    ``request_order`` is the counter that numbers the channel listings:
    ``Twitch.py``'s ``_WATCH_REWARD_REQUEST_ORDER`` itself, shared with the
    quest code.
    """

    __slots__ = (
        "state",
        "log_drop_check",
        "cache_drop_inventory_progress",
        "reward_group_finished_ids",
        "parse_twitch_datetime",
        "reward_group_prune_grace_seconds",
        "slugify",
        "utc_now",
        "request_order",
    )

    def __init__(
        self,
        *,
        state: Any,
        log_drop_check: Callable[..., Any],
        cache_drop_inventory_progress: Callable[..., Any],
        reward_group_finished_ids: Callable[..., Any],
        parse_twitch_datetime: Callable[..., Any],
        reward_group_prune_grace_seconds: Callable[..., Any],
        slugify: Callable[..., Any],
        utc_now: Callable[[], Any],
        request_order: Iterator[int],
    ) -> None:
        self.state = state
        self.log_drop_check = log_drop_check
        self.cache_drop_inventory_progress = cache_drop_inventory_progress
        self.reward_group_finished_ids = reward_group_finished_ids
        self.parse_twitch_datetime = parse_twitch_datetime
        self.reward_group_prune_grace_seconds = reward_group_prune_grace_seconds
        self.slugify = slugify
        self.utc_now = utc_now
        self.request_order = request_order


class DropInventory:
    """Reads the drops inventory and keeps the completed campaigns through
    ``DropInventoryHooks``."""

    __slots__ = ("_hooks", "_state")

    def __init__(self, hooks: DropInventoryHooks) -> None:
        self._hooks = hooks
        self._state = hooks.state

    def completed_drop_ids_from_inventory(self, inventory: dict) -> set:
        completed_ids = set()

        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            for drop in campaign.get("timeBasedDrops", []) or []:
                if not isinstance(drop, dict):
                    continue
                drop_self = drop.get("self") or {}
                if drop_self.get("isClaimed") is True and drop.get("id"):
                    completed_ids.add(str(drop["id"]))

        # Claims Twitch accepted and drops a previous session's report showed
        # captured count too: the inventory may never confirm them (for
        # example, when the game account is not linked, or once Twitch has
        # dropped the finished campaign from its in-progress list). So do
        # drops a channel's progress listing reports finished: the inventory
        # may never list their campaign at all.
        return (
            completed_ids
            | set(getattr(self._state, "accepted_drop_ids", None) or ())
            | set(getattr(self._state, "restored_finished_drop_ids", None) or ())
            | set(self._hooks.reward_group_finished_ids())
        )

    def completed_campaign_ids_from_inventory(self, inventory: dict) -> set:
        completed_ids = set()

        for completed_record in inventory.get("completedRewardCampaigns", []) or []:
            if not isinstance(completed_record, dict):
                continue
            _, campaign_id = self.completed_record_campaign(completed_record)
            # Twitch reports a reward campaign as completed once any of its
            # groups is. One that watching earns is judged by its own drops.
            if campaign_id is not None and str(campaign_id) not in (
                getattr(self._state, "watch_reward_campaigns", None) or {}
            ):
                completed_ids.add(campaign_id)

        # Twitch can briefly leave a completed campaign in the in-progress
        # collection before moving it to completedRewardCampaigns. All Drops
        # being explicitly claimed is also authoritative completion evidence,
        # as is every drop having already accrued its required watch time:
        # claiming is an inventory call that does not need more watching, so a
        # fully captured but not-yet-claimed campaign must not stay watchable.
        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            drops = campaign.get("timeBasedDrops", []) or []
            if campaign_id in [None, ""] or not drops:
                continue
            if all(
                isinstance(drop, dict)
                and isinstance(drop.get("self"), dict)
                and self.__inventory_drop_is_done(drop)
                for drop in drops
            ):
                completed_ids.add(str(campaign_id))

        return completed_ids

    def __reopened_campaign_ids_from_inventory(self, inventory: dict) -> set:
        # A campaign Twitch lists in progress with an unfinished drop has gained
        # work since it was marked completed, for example a new drop added to a
        # finished campaign. Completion that Twitch reports itself stays final.
        completed_ids = self.completed_campaign_ids_from_inventory(inventory)
        reopened_ids = set()
        for campaign in inventory.get("dropCampaignsInProgress", []) or []:
            if not isinstance(campaign, dict):
                continue
            campaign_id = campaign.get("id")
            if campaign_id in [None, ""]:
                continue
            campaign_id = str(campaign_id)
            if campaign_id in completed_ids:
                continue
            for drop in campaign.get("timeBasedDrops", []) or []:
                if (
                    isinstance(drop, dict)
                    and isinstance(drop.get("self"), dict)
                    and not self.__inventory_drop_is_done(drop)
                ):
                    reopened_ids.add(campaign_id)
                    break
        return reopened_ids

    def completed_drop_campaigns_lock(self):
        # Defensive getattr: some tests construct Twitch via __new__ and skip
        # __init__ (mirroring __claim_lock).
        lock = getattr(self._state, "completed_drop_campaigns_lock", None)
        if lock is None:
            lock = Lock()
            self._state.completed_drop_campaigns_lock = lock
        return lock

    def inventory_completions_lock(self):
        # Held while one inventory read updates both the completed campaign
        # IDs and the badge signatures, so another read cannot interleave and
        # restore a signature this one forgot. Same defensive getattr as above.
        lock = getattr(self._state, "inventory_completions_lock", None)
        if lock is None:
            lock = Lock()
            self._state.inventory_completions_lock = lock
        return lock

    def merge_completed_drop_campaigns(self, inventory: dict) -> set:
        completed_ids = self.completed_campaign_ids_from_inventory(inventory)
        # Reopening relies on completedRewardCampaigns to tell a finished
        # campaign from one with new work, so only a read that loaded it can
        # reopen anything.
        reopened_ids = (
            self.__reopened_campaign_ids_from_inventory(inventory)
            if self.drops_inventory_completions_loaded(inventory)
            else set()
        )
        # Replace the set instead of changing it in place, so a reader that
        # already holds the old set (the category discovery thread) never sees
        # it change size mid-iteration.
        with self.completed_drop_campaigns_lock():
            previous_ids = set(self._state.completed_drop_campaigns)
            reopened_previously_completed = previous_ids & reopened_ids
            self._state.completed_drop_campaigns = (
                previous_ids - reopened_ids
            ) | completed_ids
            # The inventory now backs these completions, so a later listing
            # must not take them back (see __remember_claimed_listed_campaigns).
            claims = getattr(self._state, "listing_campaign_claims", None) or {}
            backed = {
                campaign_id: (record[0], record[1], False, record[3])
                for campaign_id, record in claims.items()
                if record[2] and campaign_id in completed_ids
            }
            if backed:
                self._state.listing_campaign_claims = {**claims, **backed}
        if reopened_ids:
            self.__forget_completed_badge_signatures(
                reopened_ids,
                {
                    signature
                    for campaign in inventory.get("dropCampaignsInProgress", []) or []
                    if isinstance(campaign, dict)
                    and str(campaign.get("id")) in reopened_ids
                    and (signature := self.__campaign_full_signature(campaign))
                },
            )
        if reopened_previously_completed:
            self._hooks.log_drop_check(
                "Campaigns reopened after completion, mining them again: "
                + ", ".join(sorted(reopened_previously_completed)),
                logging.DEBUG,
            )
        return completed_ids

    def remember_claimed_listed_campaigns(self, campaigns, requested=None) -> None:
        """Count a campaign as completed once a channel's progress listing
        reports every one of its reward groups claimed (CAMPAIGN_CLAIMED_KEY).
        Twitch takes a finished campaign out of the inventory, so the
        inventory never says so, and a category verdict made before any
        listing arrived would otherwise keep the channel in the Drops slot
        until the next category refresh. The flag is read from the listing's
        raw reward groups, not from timeBasedDrops: those leave out the track,
        repeatable and other groups the miner does not model, which may still
        be unfinished. A group that is only claimable (waiting for a game
        account link) does not count: that state can lapse.

        A later listing of the same campaign that is no longer all claimed
        (Twitch added a drop to it) takes the completion back, but only one
        a listing added: the inventory's own completions are left to the
        inventory. The newest listing of a campaign decides (`requested`, the
        order its request was sent in; None for now), as in
        __remember_finished_reward_groups: requests to several channels
        finish out of order. listing_campaign_claims keeps, per listed
        campaign, (request order, claimed, added by a listing, end time or
        None). A listing of a campaign that ended more than the prune grace
        ago (__reward_group_prune_grace_seconds) is not recorded, and once
        this listing is applied, so a newer end time counts, the record of
        such a campaign is dropped, as __prune_ended_reward_groups does for
        drops: nothing watches it any more. A completion the record's listing
        owned goes with it, so an extension of the campaign starts clean and
        no stale completion outlives the record that could take it back.
        Nothing should depend on it, since an ended campaign has no
        watchable drops. A cached positive category verdict can still admit
        an ended campaign while category refreshes keep failing, as it does
        without listings. listing_claims_pruned_order keeps the newest request
        order among pruned records, so a listing in flight across a prune
        cannot complete a campaign over the verdict its record held."""
        listed = {}
        for campaign in campaigns or []:
            if not isinstance(campaign, dict) or not campaign.get("id"):
                continue
            listed[str(campaign["id"])] = (
                campaign.get(CAMPAIGN_CLAIMED_KEY) is True,
                self._hooks.parse_twitch_datetime(campaign.get("endAt")),
            )
        if not listed:
            return
        if requested is None:
            requested = (time.time(), next(self._hooks.request_order))
        order = requested[1]
        now = self._hooks.utc_now()
        grace = timedelta(seconds=self._hooks.reward_group_prune_grace_seconds())

        def ended(ends_at):
            return ends_at is not None and now > ends_at + grace

        with self.completed_drop_campaigns_lock():
            claims = dict(getattr(self._state, "listing_campaign_claims", None) or {})
            pruned_order = (
                getattr(self._state, "listing_claims_pruned_order", None) or 0
            )
            previous_ids = set(
                getattr(self._state, "completed_drop_campaigns", None) or ()
            )
            completed_ids = set(previous_ids)
            for campaign_id, (claimed, ends_at) in listed.items():
                if ended(ends_at):
                    continue
                previous = claims.get(campaign_id)
                # An unfinished listing is recorded too, even for a campaign
                # no listing has completed: an older all-claimed listing that
                # lands after it must not complete the campaign.
                # The request counter, not the clock (see
                # __remember_finished_reward_groups).
                if previous is not None and previous[0] > order:
                    continue
                # A pruned record took its request order with it. A listing
                # sent no later than the newest pruned record may be one that
                # was in flight across the prune, older than the verdict the
                # record held, so it is not recorded. The next listing is.
                if previous is None and order <= pruned_order:
                    continue
                if claimed:
                    # A listing owns the completion when it is the one that
                    # puts the id in the set, whatever an earlier record says:
                    # an inventory reopen may have taken the id out since.
                    # Otherwise it keeps what an earlier claimed listing owned.
                    added = campaign_id not in completed_ids or (
                        previous is not None and previous[1] and previous[2]
                    )
                    claims[campaign_id] = (order, True, added, ends_at)
                    completed_ids.add(campaign_id)
                else:
                    if previous is not None and previous[1] and previous[2]:
                        completed_ids.discard(campaign_id)
                    claims[campaign_id] = (order, False, False, ends_at)
            for campaign_id, record in list(claims.items()):
                if ended(record[3]):
                    if record[1] and record[2]:
                        completed_ids.discard(campaign_id)
                    pruned_order = max(pruned_order, record[0])
                    del claims[campaign_id]
            self._state.listing_campaign_claims = claims
            self._state.listing_claims_pruned_order = pruned_order
            # Replace the set, as __merge_completed_drop_campaigns does.
            if completed_ids != previous_ids:
                self._state.completed_drop_campaigns = completed_ids

    def __forget_completed_badge_signatures(self, campaign_ids, signatures=()):
        # The badge and gist matching keeps its own record of completed
        # campaigns; without this, the catalog copy of a reopened campaign
        # would still count as completed. The reopened campaigns' own
        # signatures are forgotten too, for a completion recorded without its
        # campaign ID. A signature another completed campaign still has is kept.
        with _completed_badge_signature_lock(self._state):
            signatures_by_id = (
                getattr(self._state, "completed_badge_campaign_signatures_by_id", None)
                or {}
            )
            forgotten = {
                signatures_by_id.pop(campaign_id)
                for campaign_id in campaign_ids
                if campaign_id in signatures_by_id
            } | set(signatures)
            cached = getattr(
                self._state, "completed_badge_campaign_signature_cache", None
            )
            if forgotten and cached:
                self._state.completed_badge_campaign_signature_cache = cached - (
                    forgotten - set(signatures_by_id.values())
                )

    @staticmethod
    def __inventory_drop_is_done(drop: dict) -> bool:
        drop_self = drop.get("self")
        if not isinstance(drop_self, dict):
            return False
        if drop_self.get("isClaimed") is True:
            return True
        required_minutes = drop.get("requiredMinutesWatched") or 0
        return (
            required_minutes > 0
            and (drop_self.get("currentMinutesWatched") or 0) >= required_minutes
        )

    def merge_campaign_inventory_progress(
        self, campaign: dict, inventory_campaign: dict
    ) -> dict:
        """Keep fresh campaign drops with authenticated inventory state and access."""
        if not campaign.get("timeBasedDrops"):
            merged_campaign = copy.deepcopy(inventory_campaign)
            # The fresh record's allow-list still applies when the inventory
            # carries none.
            if not isinstance(merged_campaign.get("allow"), dict) and isinstance(
                campaign.get("allow"), dict
            ):
                merged_campaign["allow"] = copy.deepcopy(campaign["allow"])
            return merged_campaign

        merged_campaign = copy.deepcopy(campaign)
        if isinstance(inventory_campaign.get("allow"), dict):
            merged_campaign["allow"] = copy.deepcopy(inventory_campaign["allow"])
        if not inventory_campaign.get("timeBasedDrops"):
            return merged_campaign

        merged_drops = merged_campaign.get("timeBasedDrops", [])
        merged_drop_ids = {
            str(drop.get("id"))
            for drop in merged_drops
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        }
        inventory_drops = {
            str(drop.get("id")): drop
            for drop in inventory_campaign.get("timeBasedDrops", []) or []
            if isinstance(drop, dict) and drop.get("id") not in [None, ""]
        }

        for drop in merged_drops:
            if not isinstance(drop, dict) or drop.get("id") in [None, ""]:
                continue
            inventory_drop = inventory_drops.get(str(drop["id"]))
            if isinstance(inventory_drop, dict) and isinstance(
                inventory_drop.get("self"), dict
            ):
                drop["self"] = inventory_drop["self"]

        for drop_id, drop in inventory_drops.items():
            if drop_id not in merged_drop_ids:
                merged_drops.append(copy.deepcopy(drop))

        return merged_campaign

    @staticmethod
    def drops_inventory_loaded(inventory) -> bool:
        """Whether an inventory from get_drops_inventory() actually loaded.

        __get_inventory returns {} when the request or its parsing fails, and
        category discovery skips (returning no categories) in that case.
        """
        return isinstance(inventory, dict) and inventory != {}

    @staticmethod
    def drops_inventory_completions_state(inventory) -> str:
        """Classify an inventory's completedRewardCampaigns field.

        "unavailable": the inventory itself did not load.
        "loaded": a list, possibly empty (an account with no completions
        gets [] rather than null).
        "errored": present but not a list; __get_inventory nulls the field
        when Twitch reports an error covering a list it did not deliver, or
        a delivered list whose entries all failed to null.
        "missing": the inventory loaded without a list and without an error
        for it. __get_inventory removes an error-free null as well, so this
        also covers a response that no longer carries the field (for example
        after a schema change) rather than a transient failure.
        """
        if not DropInventory.drops_inventory_loaded(inventory):
            return "unavailable"
        if "completedRewardCampaigns" not in inventory:
            return "missing"
        if isinstance(inventory.get("completedRewardCampaigns"), list):
            return "loaded"
        return "errored"

    @staticmethod
    def drops_inventory_completions_loaded(inventory) -> bool:
        """Whether an inventory carries a usable completedRewardCampaigns list.

        A partial Inventory response passes drops_inventory_loaded with the
        field errored to null. Errors within individual entries can leave
        usable completion IDs even without signature metadata.
        """
        return DropInventory.drops_inventory_completions_state(inventory) == "loaded"

    def completed_badge_campaign_signatures(self, inventory: dict) -> set:
        """Build (game_slug, campaign_name, ends_at_epoch) signatures for
        campaigns the authenticated account has already completed.

        Twitch's AvailableBadges query omits already-claimed Drop-campaign
        chat badges entirely, so badge-name matching alone can never
        recognize those campaigns as owned. completedRewardCampaigns in the
        authenticated inventory is available to every user (unlike the
        opt-in analytics history __fallback_reward_was_captured relies on)
        and carries the real game name, campaign name and end time, so it
        can be joined against DropBadgeCatalog's scraped campaign records by
        those human-readable fields instead of by ID (the scraper's
        campaign "id" is a locally computed hash, not Twitch's real
        campaign ID, and can never match self.completed_drop_campaigns).

        Entries with errored metadata still yield a signature when they can:
        from an earlier full read of the same campaign ID, or with an
        errored game as a wildcard (see completed_signature_matches).
        Otherwise, an entry missing its name or end time is not matched.
        """
        with _completed_badge_signature_lock(self._state):
            known_signatures_by_id = dict(
                getattr(self._state, "completed_badge_campaign_signatures_by_id", None)
                or {}
            )
        return self.__completed_badge_campaign_evidence(
            inventory, known_signatures_by_id
        )[0]

    @staticmethod
    def completed_record_campaign(completed_record):
        campaign = completed_record.get("campaign")
        if not isinstance(campaign, dict):
            campaign = completed_record
        campaign_id = campaign.get("id")
        if campaign_id in [None, ""] and isinstance(campaign.get("campaign"), dict):
            campaign_id = campaign["campaign"].get("id")
        return campaign, None if campaign_id in [None, ""] else str(campaign_id)

    def __campaign_signature_fields(self, campaign):
        """(game_slug, campaign_name, ends_at_epoch); blank fields are "" or None."""
        game = campaign.get("game")
        game_name = ""
        if isinstance(game, dict):
            game_name = str(game.get("displayName") or game.get("name") or "")
        game_slug = self._hooks.slugify(game_name.strip()) if game_name.strip() else ""
        campaign_name = str(campaign.get("name") or "").strip().casefold()
        ends_at = self._hooks.parse_twitch_datetime(
            campaign.get("endAt") or campaign.get("endsAt")
        )
        ends_at_epoch = (
            None
            if ends_at is None
            else ends_at.replace(tzinfo=timezone.utc).timestamp()
        )
        return game_slug, campaign_name, ends_at_epoch

    def __campaign_full_signature(self, campaign):
        """The campaign's signature when all three fields are known, else None."""
        game_slug, campaign_name, ends_at_epoch = self.__campaign_signature_fields(
            campaign
        )
        if game_slug and campaign_name and ends_at_epoch is not None:
            return game_slug, campaign_name, ends_at_epoch
        return None

    def __completed_badge_campaign_evidence(self, inventory, known_signatures_by_id):
        """Return (signatures, full_signatures, signatures_by_id, unsignable).

        signatures is everything usable for matching this read, including
        partial (wildcard) signatures. full_signatures holds only entries
        with all three fields, the only ones safe to keep permanently: a
        wildcard from a transient error would otherwise keep suppressing
        unrelated same-named campaigns after the error clears.
        unsignable counts entries that may belong to an active campaign but
        carry too little metadata to match it.
        """
        signatures: set[tuple] = set()
        full_signatures: set[tuple] = set()
        signatures_by_id: dict[str, tuple] = {}
        unsignable = 0
        if not isinstance(inventory, dict):
            return signatures, full_signatures, signatures_by_id, unsignable

        now_epoch = datetime.now(timezone.utc).timestamp()
        for completed_record in inventory.get("completedRewardCampaigns", []) or []:
            if not isinstance(completed_record, dict):
                unsignable += 1
                continue
            campaign, campaign_id = self.completed_record_campaign(completed_record)
            game_slug, campaign_name, ends_at_epoch = self.__campaign_signature_fields(
                campaign
            )

            if game_slug and campaign_name and ends_at_epoch is not None:
                signature = (game_slug, campaign_name, ends_at_epoch)
                signatures.add(signature)
                full_signatures.add(signature)
                if campaign_id is not None:
                    signatures_by_id[campaign_id] = signature
                continue
            if campaign_id is not None and campaign_id in known_signatures_by_id:
                signatures.add(known_signatures_by_id[campaign_id])
                continue
            if ends_at_epoch is None:
                # The end time is what tells reruns of a same-named campaign
                # apart, so it is never a wildcard.
                unsignable += 1
                continue
            if ends_at_epoch <= now_epoch:
                # Already over: it cannot match an active campaign.
                continue
            if campaign_name:
                # The game alone is too broad: a game can run several
                # campaigns ending together, such as a restricted and an
                # all-channel one, and only one of them may be complete.
                signatures.add((game_slug or None, campaign_name, ends_at_epoch))
                continue
            unsignable += 1

        return signatures, full_signatures, signatures_by_id, unsignable

    def record_completed_badge_campaigns(self, inventory):
        """Add a freshly read inventory's completions to the signature cache.

        __get_inventory is the only writer, so inventory sync, badge checks
        and category discovery all record the completions they observe while
        consumers only read. The cache only grows: a partial response that
        omits an entry must not erase it. The parsing
        runs outside the lock; merging is a union, so concurrent writers
        cannot lose each other's results.
        """
        if not self.drops_inventory_completions_loaded(inventory):
            return
        with _completed_badge_signature_lock(self._state):
            known_signatures_by_id = dict(
                getattr(self._state, "completed_badge_campaign_signatures_by_id", None)
                or {}
            )
        (
            _,
            full_signatures,
            signatures_by_id,
            unsignable,
        ) = self.__completed_badge_campaign_evidence(inventory, known_signatures_by_id)
        with _completed_badge_signature_lock(self._state):
            cached = getattr(
                self._state, "completed_badge_campaign_signature_cache", None
            )
            self._state.completed_badge_campaign_signature_cache = (
                cached or set()
            ) | full_signatures
            stored_signatures_by_id = getattr(
                self._state, "completed_badge_campaign_signatures_by_id", None
            )
            if stored_signatures_by_id is None:
                self._state.completed_badge_campaign_signatures_by_id = signatures_by_id
            else:
                stored_signatures_by_id.update(signatures_by_id)
            # Highest count warned about in the current streak. An old entry
            # without an end time stays unsignable forever, so the same count
            # never warns twice; a read with none ends the streak so a later
            # failure warns again. Warnings are at most hourly, so entries
            # that fail on alternate reads cannot warn on every read.
            previous_unsignable = getattr(
                self._state, "completed_badge_campaign_unsignable_count", 0
            )
            now = time.monotonic()
            warned_at = getattr(
                self._state, "completed_badge_campaign_unsignable_warned_at", None
            )
            warn = unsignable > previous_unsignable and (
                warned_at is None
                or now - warned_at >= COMPLETED_BADGE_UNSIGNABLE_WARNING_SECONDS
            )
            if warn:
                self._state.completed_badge_campaign_unsignable_count = unsignable
                self._state.completed_badge_campaign_unsignable_warned_at = now
            elif unsignable == 0:
                self._state.completed_badge_campaign_unsignable_count = 0
        if warn:
            logger.warning(
                f"{unsignable} completed Drop campaign(s) in the inventory lack "
                "the campaign name or end time needed to recognize them; they "
                "may be mined again until Twitch returns them in full",
                extra={"emoji": ":warning:", "category_log": True},
            )
        elif unsignable:
            self._hooks.log_drop_check(
                f"{unsignable} completed Drop campaign(s) in the inventory "
                "cannot be recognized",
                level=logging.DEBUG,
            )

    def completed_badge_campaign_signatures_or_cached(self, inventory):
        """Signatures of every completed campaign known for this inventory.

        Read-only: __get_inventory already recorded the inventory's
        completions. A loaded inventory returns the cache plus its own
        signatures (partial ones included). An inventory without the field
        at all ("missing") returns the cache, or an empty set before any
        load, so a response shape that will not recover on its own cannot
        stop badge and gist discovery indefinitely. A failed load or an
        errored field returns the cache as it is, or None before any load
        succeeded, so no consumer mistakes a failed load for "no campaign
        completed".
        """
        state = self.drops_inventory_completions_state(inventory)
        with _completed_badge_signature_lock(self._state):
            cached = getattr(
                self._state, "completed_badge_campaign_signature_cache", None
            )
            cached = None if cached is None else set(cached)
        if state == "loaded":
            return (cached or set()) | self.completed_badge_campaign_signatures(
                inventory
            )
        if state == "missing":
            return cached or set()
        return cached

    def campaign_matches_completed_signature(
        self, game_name, campaign_name, ends_at, completed_campaign_signatures
    ):
        """Match an externally sourced campaign against completed_badge_campaign_signatures.

        Joins on (game_slug, campaign_name, ends_at) the same way
        DropBadgeCatalog._matches_completed_campaign does, since both draw
        their campaign records from the same externally scraped catalog and
        neither's campaign "id" is Twitch's real campaign ID.
        """
        if ends_at is None or not completed_campaign_signatures:
            return False
        game_slug = self._hooks.slugify(game_name)
        campaign_name = str(campaign_name or "").strip().casefold()
        if not game_slug or not campaign_name:
            return False

        return completed_signature_matches(
            completed_campaign_signatures,
            game_slug,
            campaign_name,
            ends_at.replace(tzinfo=timezone.utc).timestamp(),
        )

    @staticmethod
    def __normalize_completed_reward_campaigns(inventory, error_paths):
        """Make completedRewardCampaigns say whether it can be trusted.

        A delivered list is kept when any entry survived: errors inside
        individual entries leave the rest usable (a failed metadata field can
        still leave a valid campaign ID that category discovery must treat as
        completed, and signature matching recovers what it can; see
        completed_badge_campaign_signatures). The field becomes None
        ("errored") when an error covers it (on the list or inside it, on a
        parent path, or without a path) and it carries no entry to read: no
        list, since the failure may have nulled or dropped it, or a list
        whose entries all failed to null, which says no more than a null
        list. Like a null list, it stands discovery down until a usable list
        has loaded once, even if the same entries fail on every read. An
        empty list is kept: a list that failed to resolve comes back null,
        so [] means it resolved and the errors are elsewhere. Otherwise a
        missing list is removed ("missing"): an account with no completions
        gets [], so a null or absent list without an error is a response
        shape the consumers cannot trust as "nothing completed" but also
        must not wait on forever.
        """
        key = "completedRewardCampaigns"
        completions = inventory.get(key)
        completions_path = ("currentUser", "inventory", key)
        errored = any(
            path[:3] == completions_path or completions_path[: len(path)] == path
            for path in error_paths
        )
        if isinstance(completions, list) and not (
            errored
            and completions
            and not any(isinstance(record, dict) for record in completions)
        ):
            return
        if errored:
            inventory[key] = None
        else:
            inventory.pop(key, None)

    def get_inventory(self):
        _drop_inventory_state.inventory = None
        _drop_inventory_state.started = time.monotonic()
        _drop_inventory_state.error_paths = frozenset()
        try:
            inventory_response = self._state.gql.get_inventory()
            inventory = getattr(inventory_response, "inventory", None)
            if not isinstance(inventory, dict):
                # An error on currentUser or its inventory nulls the whole
                # object. Report it like any other failed load so callers
                # never receive something they cannot read.
                logger.error(
                    "Unable to load drops inventory: Twitch returned no "
                    "inventory. Errors: "
                    f"{getattr(inventory_response, 'errors', None)}"
                )
                return {}
            error_paths = {
                tuple(error.path or []) for error in inventory_response.errors or []
            }
            self.__normalize_completed_reward_campaigns(inventory, error_paths)
            if inventory_response.errors:
                only_optional_errors = error_paths.issubset(
                    {("currentUser", "inventory", "gameEventDrops")}
                )
                message = (
                    "Twitch returned partial drops inventory data; continuing with "
                    f"the available fields. Errors: {inventory_response.errors}"
                )
                if only_optional_errors:
                    self._hooks.log_drop_check(message, level=logging.DEBUG)
                else:
                    logger.warning(message, extra={"emoji": ":warning:"})
            for awarded_drop in inventory.get("gameEventDrops", []) or []:
                if not isinstance(awarded_drop, dict):
                    continue
                cache_key = awarded_drop.get("id")
                if cache_key in [None, ""]:
                    cache_key = "|".join(
                        [
                            str(awarded_drop.get("name") or ""),
                            str(awarded_drop.get("imageURL") or ""),
                        ]
                    )
                if cache_key:
                    self._state.awarded_game_event_drops[str(cache_key)] = awarded_drop
            self._hooks.cache_drop_inventory_progress(inventory)
            with self.inventory_completions_lock():
                self.merge_completed_drop_campaigns(inventory)
                # Sync and startup inventory reads also observe completions.
                # Keep their evidence even if the next discovery-specific
                # fetch fails.
                self.record_completed_badge_campaigns(inventory)
            if self._state.log_drop_checks is True:
                campaigns_in_progress = (
                    inventory.get("dropCampaignsInProgress", []) or []
                )
                awarded_rewards = inventory.get("gameEventDrops", []) or []
                completed_campaigns = (
                    inventory.get("completedRewardCampaigns", []) or []
                )
                self._hooks.log_drop_check(
                    "inventory summary"
                    f" campaigns_in_progress={len(campaigns_in_progress)}"
                    f" game_event_rewards={len(awarded_rewards)}"
                    f" cached_game_event_rewards={len(self._state.awarded_game_event_drops)}"
                    f" completed_campaigns={len(completed_campaigns)}",
                    level=logging.DEBUG,
                )
            _drop_inventory_state.inventory = inventory
            _drop_inventory_state.error_paths = frozenset(error_paths)
            return inventory
        except RetryError as error:
            logger.error(f"Unable to load drops inventory: {error}")
            return {}
        except (ValueError, KeyError, TypeError):
            self._hooks.log_drop_check("failed to parse inventory response")
            return {}
