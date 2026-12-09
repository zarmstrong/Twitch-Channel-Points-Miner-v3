"""The drops an account has finished, kept on disk across restarts.

Twitch can drop a campaign from the inventory's in-progress list as soon as
its last reward is claimed, while channels keep advertising it until it ends.
Without a record of them, a restart makes such a campaign look unwatched
and keeps its channel in the Drops slot (#470, #473).

Each entry maps a drop ID to the time, in epoch seconds, after which it is no
longer needed: a year after its campaign ends (FINISHED_DROP_EXPIRY_GRACE in
classes/Twitch.py), or a year from when it was recorded when that end is
unknown. Expired entries are dropped when the file is loaded, and left out
whenever it is next written.

A Drop campaign only the shared gist advertises has no Twitch drop IDs, so
its completion is matched by name instead: game, campaign, reward and end
(see Twitch.__fallback_reward_was_captured). The optional "evidence" list
keeps what that match needs from the drops this account captured, so it
works after a restart without the analytics file too (#479). Each entry is
{"category", "campaign", "item_name", "drop_end_at"}, the same values a
captured row of the drop report holds, with drop_end_at as Twitch's
"%Y-%m-%dT%H:%M:%SZ". An entry is needed only until its drop ends (a gist
campaign matches it only with the same end), so it is kept
FINISHED_DROPS_EVIDENCE_GRACE_SECONDS past that, and at most
FINISHED_DROPS_EVIDENCE_LIMIT of them (the latest ending).

A repeating reward group (a quest) is mined as one drop per repeat, its ID
"<group id>#<repeat number>", and Twitch's count of the repeats granted
doesn't say for sure which repeat a group is on: it may count a repeat that
waits to be claimed only once it is claimed (#353). The running miner
numbers each repeat after the group's last listing (see
Twitch.__keep_repeat_drop_ids), so the optional "repeats" list keeps, per
reward group, what that needs after a restart: {"campaign", "group",
"repeat", "grants", "claimable", "finished", "times", "campaign_end"}, the
campaign and group IDs, the number the repeat was stored under, the count,
claimable and finished flags and number of repeats it was listed with, and
the campaign's end as Twitch gives it. An entry is needed only while its
campaign runs, so it is kept FINISHED_DROPS_REPEATS_GRACE_SECONDS past that
end, and at most FINISHED_DROPS_REPEATS_LIMIT of them (the latest ending).
Without one, a repeat is numbered from Twitch's count alone, as before.

The file stays version 1: an older miner reads only "drops" and keeps
working with a file that has evidence or repeats, and a file without either
key loads as before. A malformed evidence or repeats entry is left out (and
the file rewritten without it) without touching the drops or the other key.
"""

import json
import logging
import math
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, NamedTuple, Optional

logger = logging.getLogger(__name__)

FINISHED_DROPS_STATE_VERSION = 1
# Past its drop's end a gist campaign can no longer match an entry; the grace
# only absorbs clock differences.
FINISHED_DROPS_EVIDENCE_GRACE_SECONDS = 24 * 60 * 60
# A safety net: a busy account captures a few hundred drops a year.
FINISHED_DROPS_EVIDENCE_LIMIT = 2000
EVIDENCE_FIELDS = ("category", "campaign", "item_name", "drop_end_at")
# Past its campaign's end a reward group has no repeat left to number; the
# grace only absorbs clock differences.
FINISHED_DROPS_REPEATS_GRACE_SECONDS = 24 * 60 * 60
# A safety net: an account sees a handful of repeating groups at a time.
FINISHED_DROPS_REPEATS_LIMIT = 500
REPEAT_FIELDS = (
    "campaign",
    "group",
    "repeat",
    "grants",
    "claimable",
    "finished",
    "times",
    "campaign_end",
)
# What datetime.strptime accepts for the four formats Twitch's
# __parse_twitch_datetime reads ("%Y-%m-%dT%H:%M:%S[.%f]Z" and the same with
# "+00:00"): a four-digit year, one or two digits for the other fields, one
# to six for the fraction, letters in either case. Matched without strptime:
# its format cache lock isn't reentrant, and the saves that read the end run
# in end(), a signal handler that may interrupt a strptime holding it.
_EVIDENCE_END_PATTERN = re.compile(
    r"(\d{4})-(\d{1,2})-(\d{1,2})[Tt](\d{1,2}):(\d{1,2}):(\d{1,2})"
    r"(?:\.(\d{1,6}))?(?:[Zz]|\+00:00)"
)


def _expiry(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        # A JSON integer too large for a float (10**400) overflows both.
        if not math.isfinite(value):
            return None
        return float(value)
    except OverflowError:
        return None


def _evidence_end(value):
    """The end, in epoch seconds, of a drop_end_at the gist match can read
    (the formats Twitch.__parse_twitch_datetime reads); None otherwise.

    Takes no lock and reads no locale (see _EVIDENCE_END_PATTERN): it runs
    in every finished Drops save, end()'s included."""
    if not isinstance(value, str):
        return None
    match = _EVIDENCE_END_PATTERN.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction = match.groups()
    try:
        return datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            # Like %f: the digits given, padded to microseconds.
            int((fraction or "").ljust(6, "0")),
            tzinfo=timezone.utc,
        ).timestamp()
    except (ValueError, OverflowError):
        # Out of range, such as February 30 or second 60, as for strptime.
        return None


def finished_drop_evidence_entry(row):
    """The evidence entry, a (category, campaign, item_name, drop_end_at)
    tuple, of a captured report row or a saved entry; None when a field is
    missing or empty, or drop_end_at doesn't parse: the gist match could
    never use it."""
    if not isinstance(row, dict):
        return None
    values = tuple(row.get(field) for field in EVIDENCE_FIELDS)
    if not all(isinstance(value, str) and value.strip() for value in values):
        return None
    if _evidence_end(values[3]) is None:
        return None
    return values


def normalize_finished_drop_evidence(entries, now=None):
    """The entries to keep, as a sorted tuple: valid, deduplicated, not past
    their drop's end by more than FINISHED_DROPS_EVIDENCE_GRACE_SECONDS, and
    the FINISHED_DROPS_EVIDENCE_LIMIT latest ending of those."""
    now = time.time() if now is None else now
    kept = {}
    for entry in entries or ():
        if (
            not isinstance(entry, tuple)
            or len(entry) != len(EVIDENCE_FIELDS)
            or finished_drop_evidence_entry(dict(zip(EVIDENCE_FIELDS, entry))) is None
        ):
            continue
        ends_at = _evidence_end(entry[3])
        if ends_at + FINISHED_DROPS_EVIDENCE_GRACE_SECONDS > now:
            kept[entry] = ends_at
    if len(kept) > FINISHED_DROPS_EVIDENCE_LIMIT:
        latest = sorted(kept, key=lambda entry: (kept[entry], entry), reverse=True)
        kept = {entry: kept[entry] for entry in latest[:FINISHED_DROPS_EVIDENCE_LIMIT]}
    return tuple(sorted(kept))


def _read_evidence(payload, now):
    """(entries, stale) from the file's optional "evidence" list."""
    if "evidence" not in payload:
        return (), False
    listed = payload["evidence"]
    if not isinstance(listed, list):
        return (), True
    entries = []
    stale = False
    for item in listed:
        entry = finished_drop_evidence_entry(item)
        if entry is None:
            stale = True
        else:
            entries.append(entry)
    kept = normalize_finished_drop_evidence(entries, now)
    # Expired, repeated or over the limit: rewritten without them.
    return kept, stale or len(kept) != len(entries)


class FinishedDropRepeat(NamedTuple):
    """What a repeating reward group was last stored with (see the module
    docstring), keyed by its (campaign ID, group ID)."""

    repeat: int
    grants: int
    claimable: bool
    finished: bool
    times: int
    campaign_end: str


def _count(value, least):
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def finished_drop_repeat_entry(item):
    """((campaign ID, group ID), FinishedDropRepeat) of a saved "repeats"
    entry, or of a dict with the same fields; None when a field is missing
    or of the wrong kind, or campaign_end doesn't parse (it could never be
    pruned)."""
    if not isinstance(item, dict):
        return None
    campaign, group = item.get("campaign"), item.get("group")
    if not all(isinstance(value, str) and value.strip() for value in (campaign, group)):
        return None
    # The fields are unchecked saved values; the checks below reject the
    # entry when one is of the wrong kind.
    entry = FinishedDropRepeat(
        *(item.get(field) for field in FinishedDropRepeat._fields)  # type: ignore[arg-type]
    )
    if (
        not _count(entry.repeat, 0)
        or not _count(entry.grants, 0)
        # A group earned once has no repeat number.
        or not _count(entry.times, 2)
        or not isinstance(entry.claimable, bool)
        or not isinstance(entry.finished, bool)
        or _evidence_end(entry.campaign_end) is None
    ):
        return None
    return (campaign, group), entry


def normalize_finished_drop_repeats(entries, now=None):
    """The repeats entries to keep, {(campaign ID, group ID):
    FinishedDropRepeat} in key order: valid, not past their campaign's end
    by more than FINISHED_DROPS_REPEATS_GRACE_SECONDS, and the
    FINISHED_DROPS_REPEATS_LIMIT latest ending of those. entries is such a
    mapping, or None."""
    now = time.time() if now is None else now
    kept = {}
    for key, entry in (entries or {}).items():
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or not isinstance(entry, tuple)
            or len(entry) != len(FinishedDropRepeat._fields)
        ):
            continue
        parsed = finished_drop_repeat_entry(
            {
                "campaign": key[0],
                "group": key[1],
                **dict(zip(FinishedDropRepeat._fields, entry)),
            }
        )
        if parsed is None:
            continue
        ends_at = _evidence_end(parsed[1].campaign_end)
        if ends_at + FINISHED_DROPS_REPEATS_GRACE_SECONDS > now:
            kept[parsed[0]] = (parsed[1], ends_at)
    if len(kept) > FINISHED_DROPS_REPEATS_LIMIT:
        latest = sorted(kept, key=lambda key: (kept[key][1], key), reverse=True)
        kept = {key: kept[key] for key in latest[:FINISHED_DROPS_REPEATS_LIMIT]}
    return {key: kept[key][0] for key in sorted(kept)}


def _read_repeats(payload, now):
    """(entries, stale) from the file's optional "repeats" list."""
    if "repeats" not in payload:
        return {}, False
    listed = payload["repeats"]
    if not isinstance(listed, list):
        return {}, True
    entries = {}
    stale = False
    for item in listed:
        parsed = finished_drop_repeat_entry(item)
        if parsed is None or parsed[0] in entries:
            # Malformed, or a group listed twice: which one is right is
            # unknown, so the first is kept and the file rewritten.
            stale = True
            continue
        entries[parsed[0]] = parsed[1]
    kept = normalize_finished_drop_repeats(entries, now)
    # Ended or over the limit: rewritten without them.
    return kept, stale or len(kept) != len(entries)


class FinishedDropsLoad(NamedTuple):
    """What read_finished_drops found.

    writable is False when the file exists but could not be read (a sharing
    violation, an antivirus lock, missing permissions): replacing it would
    lose every entry it holds, so it must not be written until a later read
    succeeds. stale is True when it held expired or malformed entries, for
    the next write to leave out. warning is the message for the caller to
    log, if any. evidence holds the gist-match entries, as tuples (see
    finished_drop_evidence_entry), and repeats the reward groups' repeat
    numbers, {(campaign ID, group ID): FinishedDropRepeat}."""

    drops: dict
    writable: bool = True
    stale: bool = False
    warning: Optional[str] = None
    evidence: tuple = ()
    repeats: Mapping = MappingProxyType({})


def read_finished_drops(path, now=None, warn=True) -> FinishedDropsLoad:
    """Read the state file: a missing one starts empty; an unreadable one
    starts empty but blocks writes (writable False); a malformed one is moved
    aside to "<name>.corrupt" (replacing an older one), so the next write
    starts a fresh file. With warn False nothing is logged."""
    load = _read_finished_drops(path, now)
    if warn and load.warning is not None:
        logger.warning(load.warning)
    return load


def _read_finished_drops(path, now):
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            payload = json.load(state_file)
    except FileNotFoundError:
        return FinishedDropsLoad({})
    except OSError as error:
        return FinishedDropsLoad(
            {},
            writable=False,
            warning=(
                f"Unable to read the finished Drops state from {path}; starting "
                f"without it, and not saving it until it can be read: {error}"
            ),
        )
    except (ValueError, TypeError):
        # Invalid JSON or text: malformed, like a wrong shape below.
        payload = None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != FINISHED_DROPS_STATE_VERSION
        or not isinstance(payload.get("drops"), dict)
    ):
        return _move_aside(path)
    now = time.time() if now is None else now
    drops = {}
    stale = False
    for drop_id, value in payload["drops"].items():
        expires_at = _expiry(value)
        if drop_id in [None, ""] or expires_at is None or expires_at <= now:
            stale = True
            continue
        drops[str(drop_id)] = expires_at
    evidence, evidence_stale = _read_evidence(payload, now)
    repeats, repeats_stale = _read_repeats(payload, now)
    return FinishedDropsLoad(
        drops,
        stale=stale or evidence_stale or repeats_stale,
        evidence=evidence,
        repeats=MappingProxyType(repeats),
    )


def _move_aside(path):
    # Kept for a look rather than deleted; the next write starts afresh.
    aside = f"{os.fspath(path)}.corrupt"
    try:
        os.replace(path, aside)
    except FileNotFoundError:
        # Gone meanwhile: nothing left to lose.
        return FinishedDropsLoad({})
    except OSError as error:
        return FinishedDropsLoad(
            {},
            writable=False,
            warning=(
                f"Unsupported or malformed finished Drops state in {path}, and "
                f"unable to move it aside; starting without it, and not saving "
                f"it until it can be read: {error}"
            ),
        )
    return FinishedDropsLoad(
        {},
        warning=(
            f"Unsupported or malformed finished Drops state in {path}; moved it "
            f"to {aside} and starting without it"
        ),
    )


def load_finished_drops(path, now=None):
    """Return {drop_id: expires_at} for the entries that have not expired
    (see read_finished_drops)."""
    return read_finished_drops(path, now).drops


def save_finished_drops(
    path, drops, warn=True, errors=None, evidence=None, repeats=None
):
    """Replace the state file with these entries, the evidence entries
    (tuples, see finished_drop_evidence_entry) and the repeats entries
    ({(campaign ID, group ID): FinishedDropRepeat}) still needed; False when
    it could not. Without evidence or repeats the file has no "evidence" or
    "repeats" key, as before.

    With warn False nothing is logged; the error is appended to errors, if
    given, for the caller to log once it holds no lock."""
    target = Path(path)
    payload = {"version": FINISHED_DROPS_STATE_VERSION, "drops": dict(drops)}
    evidence = normalize_finished_drop_evidence(evidence)
    if evidence:
        payload["evidence"] = [dict(zip(EVIDENCE_FIELDS, entry)) for entry in evidence]
    repeats = normalize_finished_drop_repeats(repeats)
    if repeats:
        payload["repeats"] = [
            {"campaign": campaign, "group": group, **entry._asdict()}
            for (campaign, group), entry in repeats.items()
        ]
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as state_file:
            temporary = state_file.name
            json.dump(payload, state_file, indent=2, sort_keys=True)
            state_file.flush()
            os.fsync(state_file.fileno())
        os.replace(temporary, target)
        return True
    except (OSError, TypeError, ValueError) as error:
        if errors is not None:
            errors.append(error)
        if warn:
            logger.warning(
                f"Unable to save the finished Drops state to {target}: {error}"
            )
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return False
