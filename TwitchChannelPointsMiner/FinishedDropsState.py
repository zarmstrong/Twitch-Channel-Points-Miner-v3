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
"""

import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

FINISHED_DROPS_STATE_VERSION = 1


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


class FinishedDropsLoad(NamedTuple):
    """What read_finished_drops found.

    writable is False when the file exists but could not be read (a sharing
    violation, an antivirus lock, missing permissions): replacing it would
    lose every entry it holds, so it must not be written until a later read
    succeeds. stale is True when it held expired or malformed entries, for
    the next write to leave out. warning is the message for the caller to
    log, if any."""

    drops: dict
    writable: bool = True
    stale: bool = False
    warning: Optional[str] = None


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
    return FinishedDropsLoad(drops, stale=stale)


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


def save_finished_drops(path, drops, warn=True, errors=None):
    """Replace the state file with these entries; False when it could not.

    With warn False nothing is logged; the error is appended to errors, if
    given, for the caller to log once it holds no lock."""
    target = Path(path)
    payload = {"version": FINISHED_DROPS_STATE_VERSION, "drops": dict(drops)}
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
