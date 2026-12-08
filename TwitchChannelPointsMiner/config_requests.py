"""What became of the Config tab's /config writes, by request id.

A Config tab save (``POST /config``) that gets no answer may or may not have
been applied, so the dashboard reloads ``/config`` to show what config.py
holds. A POST the server has received but that hasn't taken
``CONFIG_FILE_MUTEX`` yet (still queued in the HTTP server, say) could be
written after that reload is answered, and the tab would show the config.py
from before it.

So each save sends a request id of its own (``REQUEST_ID_HEADER``), and the
reload after a lost answer names that id (``REQUEST_ID_PARAM``). The reload
waits, without holding ``CONFIG_FILE_MUTEX``, for that write to finish. If it
hasn't finished in time, the reload cancels it under the mutex, so it can no
longer be applied, and reads config.py under the same hold: what the reload
reports matches the config.py it returns.

Memory is bounded: the registry keeps at most ``MAX_REQUEST_IDS`` ids and
forgets an id ``REQUEST_ID_TTL_SECONDS`` after it was first seen, oldest
first. A reload is sent within seconds of the lost answer, so an id is only
forgotten long after anyone could ask about it.
"""

import re
import threading
import time
from collections import OrderedDict

REQUEST_ID_HEADER = "X-Config-Request-Id"
REQUEST_ID_PARAM = "request_id"
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")

MAX_REQUEST_IDS = 256
REQUEST_ID_TTL_SECONDS = 10 * 60
# How long a reload waits for the write it names before cancelling it.
OUTCOME_WAIT_SECONDS = 10
# A write this process never saw may have been applied by the process before
# it, if the miner started this recently: the dashboard gives up on a save
# after 60 s, and its reload waits OUTCOME_WAIT_SECONDS more. Such a write is
# reported "unknown" instead of "cancelled".
RESTART_UNCERTAIN_SECONDS = 5 * 60

RECEIVED = "received"
APPLIED = "applied"
REFUSED = "refused"
FAILED = "failed"
CANCELLED = "cancelled"
UNKNOWN = "unknown"
FINAL_STATUSES = frozenset({APPLIED, REFUSED, FAILED, CANCELLED})


def valid_request_id(value):
    return isinstance(value, str) and REQUEST_ID_RE.fullmatch(value) is not None


class ConfigRequestRegistry:
    def __init__(
        self,
        max_ids=MAX_REQUEST_IDS,
        ttl_seconds=REQUEST_ID_TTL_SECONDS,
        clock=time.monotonic,
    ):
        self.max_ids = max_ids
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._started = clock()
        self._condition = threading.Condition()
        # id -> {"status", "error", "arrived", "seen"}, in the order the ids
        # were first seen. "seen" never changes, so the oldest entry is first.
        self._entries = OrderedDict()

    def _prune(self):
        cutoff = self._clock() - self.ttl_seconds
        while self._entries:
            request_id, entry = next(iter(self._entries.items()))
            if entry["seen"] > cutoff and len(self._entries) <= self.max_ids:
                break
            del self._entries[request_id]

    def _add(self, request_id, status, error=None, arrived=True):
        # arrived is False for an id a reload cancelled before its POST came.
        self._entries[request_id] = {
            "status": status,
            "error": error,
            "arrived": arrived,
            "seen": self._clock(),
        }
        self._prune()

    def receive(self, request_id):
        """Records that a POST with this id has started.

        Returns None when the id is new. Otherwise returns the status the id
        already has, and the POST must not be applied: the same save is never
        written twice, and a cancelled one never at all.
        """
        with self._condition:
            self._prune()
            entry = self._entries.get(request_id)
            if entry is not None:
                return entry["status"]
            self._add(request_id, RECEIVED)
            return None

    def cancelled(self, request_id):
        """True when a reload gave up on this id. Ask under CONFIG_FILE_MUTEX,
        right before applying the write."""
        with self._condition:
            entry = self._entries.get(request_id)
            return entry is not None and entry["status"] == CANCELLED

    def finish(self, request_id, status, error=None):
        """Records the final status of a POST and wakes the reloads waiting
        for it. A cancelled id stays cancelled."""
        with self._condition:
            entry = self._entries.get(request_id)
            if entry is None:
                # Forgotten while the write waited (see the module docstring).
                self._add(request_id, status, error)
            elif entry["status"] not in FINAL_STATUSES:
                entry["status"] = status
                entry["error"] = error
            self._condition.notify_all()

    def wait(self, request_id, timeout):
        """Waits up to timeout seconds for the id to get a final status."""
        deadline = self._clock() + timeout
        with self._condition:
            while True:
                entry = self._entries.get(request_id)
                if entry is not None and entry["status"] in FINAL_STATUSES:
                    return
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return
                self._condition.wait(remaining)

    def settle(self, request_id):
        """The outcome of the id, cancelling it if it has none yet. Call it
        under CONFIG_FILE_MUTEX: a write decides whether to apply under that
        mutex too, so a cancelled one is never applied afterwards."""
        with self._condition:
            entry = self._entries.get(request_id)
            if entry is None:
                # Not arrived yet: the record makes it refused if it does.
                self._add(request_id, CANCELLED, arrived=False)
                entry = self._entries.get(request_id) or {
                    "status": CANCELLED,
                    "error": None,
                    "arrived": False,
                }
                self._condition.notify_all()
            elif entry["status"] not in FINAL_STATUSES:
                entry["status"] = CANCELLED
                entry["error"] = None
                self._condition.notify_all()
            status = entry["status"]
            if (
                not entry["arrived"]
                and self._clock() - self._started < RESTART_UNCERTAIN_SECONDS
            ):
                status = UNKNOWN
            return {"id": request_id, "status": status, "error": entry["error"]}

    def __len__(self):
        with self._condition:
            return len(self._entries)


CONFIG_REQUESTS = ConfigRequestRegistry()
