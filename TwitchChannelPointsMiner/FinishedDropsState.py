"""The drops an account has finished, kept on disk across restarts.

Twitch can drop a campaign from the inventory's in-progress list as soon as
its last reward is claimed, while channels keep advertising it until it ends.
Without a record of them, a restart makes such a campaign look unwatched
and keeps its channel in the Drops slot (#470, #473).

Each entry maps a drop ID to the time, in epoch seconds, after which it is no
longer needed: a drop whose own window has ended is skipped by every check
that reads these IDs.
"""

import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

FINISHED_DROPS_STATE_VERSION = 1


def _expiry(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def load_finished_drops(path, now=None):
    """Return {drop_id: expires_at} for the entries that have not expired."""
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            payload = json.load(state_file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as error:
        logger.warning(
            "Unable to read the finished Drops state from %s; starting without "
            "it: %s",
            path,
            error,
        )
        return {}
    if (
        not isinstance(payload, dict)
        or payload.get("version") != FINISHED_DROPS_STATE_VERSION
        or not isinstance(payload.get("drops"), dict)
    ):
        logger.warning(
            "Unsupported or malformed finished Drops state in %s; starting "
            "without it",
            path,
        )
        return {}
    now = time.time() if now is None else now
    drops = {}
    for drop_id, value in payload["drops"].items():
        expires_at = _expiry(value)
        if drop_id in [None, ""] or expires_at is None or expires_at <= now:
            continue
        drops[str(drop_id)] = expires_at
    return drops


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
