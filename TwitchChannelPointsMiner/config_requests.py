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

The registry keeps three stores:

- Writes in flight: a POST between ``receive()`` and ``finish()``. They are
  never forgotten, so a write a reload cancelled always sees that under the
  mutex, however many other ids came and went meanwhile. Each one is a
  request handler thread of the HTTP server (waitress runs ``threads=8``,
  see ``AnalyticsServer.run()``), so there are never more than that.
- Finished writes (applied, refused, failed, or cancelled while in flight):
  at most ``MAX_REQUEST_IDS``, each forgotten ``REQUEST_ID_TTL_SECONDS``
  after it finished, oldest first. The dashboard asks about a write within
  seconds of giving up on it (60 s after sending it), so one is only
  forgotten by age long after anyone could ask about it. A burst of writes
  can push out one that finished recently, though, and a reload may yet ask
  about that one, so the registry remembers when the newest write it forgot
  that way had finished (``_evicted_high_water``).
- Tombstones of ids a reload cancelled before their POST arrived, so that
  POST is refused if it comes. At most ``MAX_REQUEST_IDS``, and only age
  removes one: a tombstone is forgotten ``REQUEST_ID_TTL_SECONDS`` (10
  minutes) after it was recorded. The dashboard gave up on that POST after
  60 s; one still queued in the HTTP server 10 minutes later would mean a
  server stuck far worse than any queue it is built for. When every
  tombstone is still that young, no new one is recorded, and the reload
  reports the write as "unknown" (it may still be applied).

A reload reports "unknown" instead of "cancelled" whenever the registry
can't tell whether it ever saw the write: see ``settle()``.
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
# A write the registry has no record of may have been applied unseen: by the
# process before this one, if the miner started this recently, or as one of
# the finished writes forgotten to make room, if one that finished this
# recently was. The dashboard gives up on a save after 60 s, and its reload
# waits OUTCOME_WAIT_SECONDS more. Such a write is reported "unknown"
# instead of "cancelled".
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
        # id -> RECEIVED, or CANCELLED once a reload gave up on it. Never
        # pruned (see the module docstring).
        self._in_flight = {}
        # id -> {"status", "error", "seen"}, "seen" being when it finished,
        # in that order, so the oldest is first.
        self._finished = OrderedDict()
        # id -> {"status" (what the reload reported), "error", "seen"},
        # oldest first.
        self._tombstones = OrderedDict()
        # When the newest finished write forgotten to make room had finished.
        self._evicted_high_water = None

    def _prune(self):
        cutoff = self._clock() - self.ttl_seconds
        while self._finished:
            request_id, entry = next(iter(self._finished.items()))
            if entry["seen"] <= cutoff:
                del self._finished[request_id]
            elif len(self._finished) > self.max_ids:
                del self._finished[request_id]
                if (
                    self._evicted_high_water is None
                    or entry["seen"] > self._evicted_high_water
                ):
                    self._evicted_high_water = entry["seen"]
            else:
                break
        while self._tombstones:
            request_id, entry = next(iter(self._tombstones.items()))
            if entry["seen"] > cutoff:
                break
            del self._tombstones[request_id]

    def _uncertain(self):
        """True when an id with no record may have been applied unseen."""
        window_start = self._clock() - RESTART_UNCERTAIN_SECONDS
        if self._started > window_start:
            return True
        return (
            self._evicted_high_water is not None
            and self._evicted_high_water >= window_start
        )

    def receive(self, request_id):
        """Records that a POST with this id has started.

        Returns None when the id is new. Otherwise returns the status the id
        already has, and the POST must not be applied: the same save is never
        written twice, and a cancelled one never at all.
        """
        with self._condition:
            self._prune()
            if request_id in self._in_flight:
                return self._in_flight[request_id]
            entry = self._finished.get(request_id)
            if entry is not None:
                return entry["status"]
            if request_id in self._tombstones:
                return CANCELLED
            self._in_flight[request_id] = RECEIVED
            return None

    def cancelled(self, request_id):
        """True when a reload gave up on this id. Ask under
        CONFIG_FILE_MUTEX, right before applying the write. An id that isn't
        in flight (receive() never recorded it) counts as cancelled: nothing
        then says a reload hasn't given up on it."""
        with self._condition:
            if request_id in self._in_flight:
                return self._in_flight[request_id] == CANCELLED
            entry = self._finished.get(request_id)
            return entry is None or entry["status"] == CANCELLED

    def finish(self, request_id, status, error=None):
        """Records the final status of a POST and wakes the reloads waiting
        for it. A cancelled id stays cancelled, and one that already
        finished keeps its status. Only a write in flight is recorded: the
        POST handler's last-resort "failed" (its ``finally``) must not
        bring back, as failed, an outcome it recorded that was evicted
        since."""
        with self._condition:
            if request_id not in self._in_flight:
                return
            if self._in_flight.pop(request_id) == CANCELLED:
                status, error = CANCELLED, None
            self._finished[request_id] = {
                "status": status,
                "error": error,
                "seen": self._clock(),
            }
            self._prune()
            self._condition.notify_all()

    def _has_outcome(self, request_id):
        return (
            request_id in self._finished
            or request_id in self._tombstones
            or self._in_flight.get(request_id) == CANCELLED
        )

    def wait(self, request_id, timeout):
        """Waits up to timeout seconds for the id to get a final status."""
        deadline = self._clock() + timeout
        with self._condition:
            while not self._has_outcome(request_id):
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return
                self._condition.wait(remaining)

    def settle(self, request_id):
        """The outcome of the id, cancelling it if it has none yet. Call it
        under CONFIG_FILE_MUTEX: a write decides whether to apply under that
        mutex too, so a cancelled one is never applied afterwards.

        An id with no record gets a tombstone, so its POST is refused if it
        comes later. It is reported "unknown" when it may have been applied
        unseen (RESTART_UNCERTAIN_SECONDS), and "cancelled" otherwise. When
        there is no room for a tombstone, its POST could still be applied,
        so it is reported "unknown" and nothing is recorded.
        """
        with self._condition:
            self._prune()
            if request_id in self._in_flight:
                # Received but not written yet: now it never will be.
                self._in_flight[request_id] = CANCELLED
                self._condition.notify_all()
                return {"id": request_id, "status": CANCELLED, "error": None}
            entry = self._finished.get(request_id) or self._tombstones.get(request_id)
            if entry is None:
                if len(self._tombstones) >= self.max_ids:
                    return {"id": request_id, "status": UNKNOWN, "error": None}
                entry = {
                    "status": UNKNOWN if self._uncertain() else CANCELLED,
                    "error": None,
                    "seen": self._clock(),
                }
                self._tombstones[request_id] = entry
                self._condition.notify_all()
            return {
                "id": request_id,
                "status": entry["status"],
                "error": entry["error"],
            }

    def __len__(self):
        with self._condition:
            return len(self._in_flight) + len(self._finished) + len(self._tombstones)


CONFIG_REQUESTS = ConfigRequestRegistry()
