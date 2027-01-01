"""A claimed drop's Drops report rows that could not be written are written
again by a claim thread (#708).

Twitch accepting a claim is the one moment the claim path writes the drop's
row as captured; nothing else usually writes a claimed drop's row again, so
a write that fails there (a full or failing disk, the file locked on
Windows) used to leave the file with the older, often in-progress, row for
good. These tests run the real claim, the real Drops report writer over a
real file, and the real retry thread, failing the file's replace as a disk
does. Only Twitch's answer and the retry thread's wait between tries are
stood in for.
"""

import importlib
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.entities.Drop import Drop
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from tests.test_twitch_drop_claim import bare_twitch

twitch_module = importlib.import_module("TwitchChannelPointsMiner.classes.Twitch")

CAMPAIGN_NAME = "Example Campaign"
CATEGORY_NAME = "Example Game"
REPORT_FILE = "drops_by_category.json"
RETRY_THREAD = "Drop claim report retry"


def make_drop(drop_id="drop-1", instance_id=None, minutes=5):
    drop = Drop(
        {
            "id": drop_id,
            "name": "Reward",
            "benefitEdges": [{"benefit": {"name": "Badge"}}],
            "requiredMinutesWatched": 10,
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
        }
    )
    drop.update(
        {
            "hasPreconditionsMet": True,
            "currentMinutesWatched": minutes,
            "dropInstanceID": instance_id or f"instance-{drop_id}",
            "isClaimed": False,
        }
    )
    return drop


def report_twitch(monkeypatch, tmp_path):
    """A Twitch whose claims Twitch accepts, writing the Drops report to
    tmp_path the real way, with its own locks."""
    twitch = bare_twitch(monkeypatch)
    twitch.gql = SimpleNamespace(
        claim_drop_rewards=lambda instance_id: SimpleNamespace(
            status="ELIGIBLE_FOR_ALL", errors=[]
        )
    )
    monkeypatch.setattr(
        Twitch,
        "_Twitch__drop_variant_entries_from_drop",
        lambda self, drop: [{"name": drop.name, "benefit": drop.benefit}],
    )
    monkeypatch.setattr(Settings, "enable_analytics", True)
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    twitch.analytics_mutex = threading.RLock()
    twitch.drops_report_file_lock = threading.RLock()
    twitch.drop_report_order_lock = threading.RLock()
    twitch.watch_reward_lock = threading.Lock()
    twitch.claim_drop_lock = threading.Lock()
    twitch.drop_claim_report_lock = threading.Lock()
    twitch.drop_claim_threads_lock = threading.RLock()
    twitch.prompt_claim_pass_lock = threading.Lock()
    twitch.drop_report_state = {}
    twitch.drop_progress_last_saved = {}
    twitch.drop_status_last_saved = {}
    twitch.track_drop_item_art = False
    twitch.accepted_drop_ids = frozenset()
    return twitch


def save_progress(twitch, drop):
    """The row the minute watcher or the inventory sync writes."""
    twitch._Twitch__save_drop_progress_analytics(
        drop,
        campaign_name_override=CAMPAIGN_NAME,
        category_name_override=CATEGORY_NAME,
    )


def inventory_snapshot(twitch, minutes):
    """The row the inventory sync writes for the drop, claimed."""
    twitch._Twitch__save_drop_snapshot_from_dict(
        {
            "id": "drop-1",
            "name": "Reward",
            "benefitEdges": [{"benefit": {"name": "Badge"}}],
            "requiredMinutesWatched": 10,
            "startAt": "2020-01-01T00:00:00Z",
            "endAt": "2099-01-01T00:00:00Z",
            "self": {
                "hasPreconditionsMet": True,
                "currentMinutesWatched": minutes,
                "dropInstanceID": "instance-drop-1",
                "isClaimed": True,
            },
        },
        campaign_name_override=CAMPAIGN_NAME,
        category_name_override=CATEGORY_NAME,
    )


def claim(twitch, drop, defer_report=False, earned=True):
    if earned:
        drop.current_minutes_watched = drop.minutes_required
        drop.percentage_progress = 100
    assert (
        twitch.claim_drop(
            drop,
            campaign_name_override=CAMPAIGN_NAME,
            category_name_override=CATEGORY_NAME,
            defer_report=defer_report,
        )
        is True
    )


def file_rows(tmp_path):
    report = tmp_path / REPORT_FILE
    if not report.exists():
        return {}
    data = json.loads(report.read_text())
    return {row["drop_id"]: row for row in data["drops"]}


def memory_rows(twitch):
    return {row["drop_id"]: row for row in twitch.drop_report_snapshot().values()}


def progress_of(row):
    return (row["status"], row["current_minutes_watched"])


def kept(twitch):
    # Read defensively: master has no such store, and the tests then fail
    # on what they assert about the report, not on a missing name.
    return sorted(
        key[0] for key in (getattr(twitch, "drop_claim_unwritten_rows", None) or {})
    )


def observe(twitch, tmp_path):
    return {
        "file": file_rows(tmp_path),
        "memory": memory_rows(twitch),
        "kept": kept(twitch),
    }


class FailingReplace:
    """os.replace failing onto the Drops report file with each error in
    `errors`, in order, then replacing it; counts the replaces tried."""

    def __init__(self, monkeypatch, errors=()):
        self.errors = list(errors)
        self.raised = []
        self.calls = 0
        self.real_replace = twitch_module.os.replace
        monkeypatch.setattr(twitch_module.os, "replace", self)

    def fail(self, *errors):
        self.errors.extend(errors)

    def __call__(self, source, target, *args, **kwargs):
        if str(target).endswith(REPORT_FILE):
            self.calls += 1
            if self.errors:
                error = self.errors.pop(0)
                self.raised.append(error)
                raise error
        return self.real_replace(source, target, *args, **kwargs)


class RetryClock:
    """Stands in for drop_claim_stop_event, the event the retry thread waits
    on between tries (__pause_claims). A wait returns once `go` is set: the
    first `stop_after` say the miner runs on, later ones that it stops.
    Before each try, `seen` gets the report and `between[n]` runs."""

    def __init__(self, twitch, tmp_path, stop_after=10):
        self.twitch = twitch
        self.tmp_path = tmp_path
        self.stop_after = stop_after
        self.go = threading.Event()
        self.stopped = False
        self.waits = 0
        self.seen = []
        self.between = {}
        twitch.drop_claim_stop_event = self

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True
        self.go.set()

    def wait(self, timeout=None):
        assert self.go.wait(10)
        number = self.waits
        self.waits += 1
        self.seen.append(observe(self.twitch, self.tmp_path))
        self.between.get(number, lambda: None)()
        if number >= self.stop_after:
            self.stopped = True
        return self.stopped


def record_started_threads(monkeypatch):
    started = []
    real_start = Twitch._Twitch__start_drop_claim_thread

    def recording(self, target, name, *args, **kwargs):
        started.append(name)
        return real_start(self, target, name, *args, **kwargs)

    monkeypatch.setattr(Twitch, "_Twitch__start_drop_claim_thread", recording)
    return started


def join_claim_threads(twitch):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        threads = list(getattr(twitch, "drop_claim_threads", None) or ())
        if not threads:
            return
        for thread in threads:
            thread.join(timeout=10)
    assert not getattr(twitch, "drop_claim_threads", None), "claim threads left"


def retry_thread_ended(twitch):
    return getattr(twitch, "drop_claim_retry_running", False) is False


@pytest.mark.parametrize(
    "error", [OSError(28, "No space left on device"), ValueError("bad value")]
)
def test_claim_row_that_could_not_be_written_is_written_by_the_retry_thread(
    monkeypatch, tmp_path, caplog, error
):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [error])
    clock = RetryClock(twitch, tmp_path)
    started = record_started_threads(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        claim(twitch, drop)
        clock.go.set()
        join_claim_threads(twitch)

    assert replace.raised == [error]
    after = observe(twitch, tmp_path)
    # Written by the retry: the file has the row memory has, captured.
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["file"]["drop-1"] == after["memory"]["drop-1"]
    # Before the try, the file kept the row from before the claim, while
    # memory had it captured and the claim was kept.
    [before] = clock.seen
    assert progress_of(before["file"]["drop-1"]) == ("in_progress", 5)
    assert progress_of(before["memory"]["drop-1"]) == ("captured", 10)
    assert before["kept"] == ["drop-1"]
    assert "trying again with the next pass" in caplog.text
    assert started == [RETRY_THREAD]
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_claim_row_write_failing_again_is_tried_after_the_next_wait(
    monkeypatch, tmp_path, caplog
):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full"), OSError("full")])
    clock = RetryClock(twitch, tmp_path)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        claim(twitch, drop)
        clock.go.set()
        join_claim_threads(twitch)

    assert len(replace.raised) == 2
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert [
        (progress_of(seen["file"]["drop-1"]), seen["kept"]) for seen in clock.seen
    ] == [
        (("in_progress", 5), ["drop-1"]),
        (("in_progress", 5), ["drop-1"]),
    ]
    assert caplog.text.count("trying again with the next pass") == 2
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_claim_row_write_failing_unexpectedly_is_not_tried_again(
    monkeypatch, tmp_path, caplog
):
    # Only errors another try can get past keep the claim; anything else is
    # logged, as before.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    FailingReplace(monkeypatch, [RuntimeError("unexpected")])
    clock = RetryClock(twitch, tmp_path)
    started = record_started_threads(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        claim(twitch, drop)
        clock.go.set()
        join_claim_threads(twitch)

    assert started == [] and clock.seen == []
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("in_progress", 5)
    assert after["kept"] == []
    assert "Unable to save a claimed drop to the Drops data" in caplog.text
    assert "trying again with the next pass" not in caplog.text


def test_quest_claim_rows_written_after_the_claim_are_retried_too(
    monkeypatch, tmp_path
):
    # A quest claim's rows are written by the claim report writer thread,
    # after the claim pass moves on (defer_report, #377).
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path)
    started = record_started_threads(monkeypatch)

    claim(twitch, drop, defer_report=True)
    deadline = time.monotonic() + 10
    while not replace.raised and time.monotonic() < deadline:
        time.sleep(0.01)
    clock.go.set()
    join_claim_threads(twitch)

    assert started == ["Drop claim report", RETRY_THREAD]
    [before] = clock.seen
    assert progress_of(before["file"]["drop-1"]) == ("in_progress", 5)
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert (before["kept"], after["kept"]) == (["drop-1"], [])


def test_claims_kept_for_a_retry_are_bounded_and_share_one_thread(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(Twitch, "DROP_CLAIM_UNWRITTEN_LIMIT", 2, raising=False)
    twitch = report_twitch(monkeypatch, tmp_path)
    drops = [make_drop(f"drop-{number}") for number in (1, 2, 3)]
    for drop in drops:
        save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    clock = RetryClock(twitch, tmp_path)
    started = record_started_threads(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        for drop in drops:
            replace.fail(OSError("disk full"))
            claim(twitch, drop)
        clock.go.set()
        join_claim_threads(twitch)

    after = observe(twitch, tmp_path)
    # The oldest is given up on, and said so.
    assert {drop_id: progress_of(row) for drop_id, row in after["file"].items()} == {
        "drop-1": ("in_progress", 5),
        "drop-2": ("captured", 10),
        "drop-3": ("captured", 10),
    }
    [before] = clock.seen
    assert before["kept"] == ["drop-2", "drop-3"]
    assert "Giving up on writing claimed drop drop-1" in caplog.text
    assert started == [RETRY_THREAD]
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_retry_never_puts_back_an_older_copy_of_the_captured_row(monkeypatch, tmp_path):
    # Between the failed write and its retry, the minute watcher writes its
    # older copy of the drop (in progress, fewer minutes), and that write
    # fails too. The report in memory keeps the captured row throughout, and
    # the retry writes that row, not the watcher's.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path)
    watched = []

    def watcher_writes_its_older_copy():
        replace.fail(OSError("disk full"))
        with pytest.raises(OSError):
            save_progress(twitch, make_drop(minutes=7))
        watched.append(memory_rows(twitch)["drop-1"])

    clock.between[0] = watcher_writes_its_older_copy
    claim(twitch, drop)
    claimed = memory_rows(twitch)["drop-1"]
    clock.go.set()
    join_claim_threads(twitch)

    assert len(replace.raised) == 2
    after = observe(twitch, tmp_path)
    assert progress_of(after["memory"]["drop-1"]) == ("captured", 10)
    assert after["file"]["drop-1"] == after["memory"]["drop-1"]
    assert [progress_of(row) for row in watched] == [("captured", 10)]
    assert after["memory"]["drop-1"]["x"] >= claimed["x"]
    assert after["kept"] == []


@pytest.mark.parametrize("newer_write_fails", [False, True])
def test_retry_keeps_a_newer_captured_row_of_the_drop(
    monkeypatch, tmp_path, newer_write_fails
):
    # Twitch accepted the claim while the drop read 5 of its 10 minutes, and
    # the claim's write failed. An inventory sync then stores the claimed
    # drop with all its minutes (and its own write may fail too). The retry
    # must bring the file up to that row, not put the claim's 5 minutes
    # back in memory and the file.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop(minutes=5)
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path)

    def inventory_reads_it_claimed():
        if newer_write_fails:
            replace.fail(OSError("disk full"))
            with pytest.raises(OSError):
                inventory_snapshot(twitch, 10)
        else:
            inventory_snapshot(twitch, 10)

    clock.between[0] = inventory_reads_it_claimed
    claim(twitch, drop, earned=False)
    assert progress_of(memory_rows(twitch)["drop-1"]) == ("captured", 5)
    clock.go.set()
    join_claim_threads(twitch)

    after = observe(twitch, tmp_path)
    assert progress_of(after["memory"]["drop-1"]) == ("captured", 10)
    assert after["file"]["drop-1"] == after["memory"]["drop-1"]
    assert after["kept"] == []


@pytest.mark.parametrize("newer_row", [None, "written", "write fails"])
def test_claim_whose_row_never_reached_memory_is_given_up(
    monkeypatch, tmp_path, caplog, newer_row
):
    # A claim is kept because memory holds its captured row that the file
    # lacks. Should memory hold none (the claim's save failed before storing
    # it), the claim's own row is not written from the claim: it could
    # replace a newer row of the drop (an inventory sync's, with all its
    # minutes). It is given up on, as before there were retries, and the
    # retry writes nothing.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    report_class = type(twitch._Twitch__drop_report())
    real_save = report_class.save_drop_claim_analytics
    refused = []

    def refused_once(report, *args, **kwargs):
        if not refused and kwargs.get("status", "captured") == "captured":
            refused.append(True)
            raise OSError("report file unavailable")
        return real_save(report, *args, **kwargs)

    monkeypatch.setattr(report_class, "save_drop_claim_analytics", refused_once)
    replace = FailingReplace(monkeypatch)
    clock = RetryClock(twitch, tmp_path)
    before_retry = {}

    def inventory_reads_it_claimed():
        if newer_row == "write fails":
            replace.fail(OSError("disk full"))
            with pytest.raises(OSError):
                inventory_snapshot(twitch, 10)
        elif newer_row == "written":
            inventory_snapshot(twitch, 10)
        before_retry.update(observe(twitch, tmp_path), replaces=replace.calls)

    clock.between[0] = inventory_reads_it_claimed

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        # Accepted with lagging minutes when a newer row follows.
        claim(twitch, drop, earned=newer_row is None)
        clock.go.set()
        join_claim_threads(twitch)

    assert refused == [True]
    [first] = clock.seen
    assert progress_of(first["memory"]["drop-1"]) == ("in_progress", 5)
    assert first["kept"] == ["drop-1"]
    after = observe(twitch, tmp_path)
    # The retry changed neither memory nor the file, and wrote nothing.
    assert after["memory"] == before_retry["memory"]
    assert after["file"] == before_retry["file"]
    assert replace.calls == before_retry["replaces"]
    assert after["kept"] == []
    assert "the report holds no captured row of it" in caplog.text


def test_retry_thread_tries_once_more_as_the_miner_stops(monkeypatch, tmp_path):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path, stop_after=0)

    claim(twitch, drop)
    clock.go.set()
    join_claim_threads(twitch)

    assert clock.waits == 1
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_claim_still_failing_as_the_miner_stops_is_not_tried_again(
    monkeypatch, tmp_path
):
    # The retry thread ends after its try at the stop, so shutdown's join
    # of the claim threads is not held up by a disk that stays full.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full"), OSError("full")])
    clock = RetryClock(twitch, tmp_path, stop_after=0)

    claim(twitch, drop)
    clock.go.set()
    join_claim_threads(twitch)

    assert (clock.waits, len(replace.raised)) == (1, 2)
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("in_progress", 5)
    assert after["kept"] == ["drop-1"] and retry_thread_ended(twitch)


def test_claim_whose_write_fails_while_the_miner_stops_is_tried_on_its_thread(
    monkeypatch, tmp_path
):
    # The claim was sent before the stop and Twitch answers after it: its
    # write fails once the retry thread can no longer be started, so it is
    # tried again on the claim's own thread, which shutdown waits for.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("file locked")])
    clock = RetryClock(twitch, tmp_path)
    started = record_started_threads(monkeypatch)

    def answered_after_the_stop(instance_id):
        clock.stopped = True
        return SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])

    twitch.gql = SimpleNamespace(claim_drop_rewards=answered_after_the_stop)
    claim(twitch, drop)
    join_claim_threads(twitch)

    assert len(replace.raised) == 1
    assert started == [RETRY_THREAD] and clock.seen == []
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_claim_kept_during_the_retry_at_the_stop_gets_its_own_try(
    monkeypatch, tmp_path
):
    # The retry thread makes its try at the stop; a claim whose write fails
    # meanwhile finds the thread still running, so the thread tries it too
    # before it ends.
    twitch = report_twitch(monkeypatch, tmp_path)
    first, second = make_drop("drop-1"), make_drop("drop-2")
    save_progress(twitch, first)
    save_progress(twitch, second)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path, stop_after=0)
    started = record_started_threads(monkeypatch)
    real_note = Twitch._Twitch__note_claim_rows
    late_claims = []

    def note_then_a_late_claim(self, claim_rows, written, retry=False):
        real_note(self, claim_rows, written, retry)
        if retry and not late_claims:
            # Sent before the stop, answered after it.
            late_claims.append(claim_rows["key"])
            replace.fail(OSError("disk full"))
            clock.stopped = False
            claim(twitch, second)

    def answered_after_the_stop(instance_id):
        clock.stopped = True
        return SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])

    monkeypatch.setattr(Twitch, "_Twitch__note_claim_rows", note_then_a_late_claim)
    claim(twitch, first)
    twitch.gql = SimpleNamespace(claim_drop_rewards=answered_after_the_stop)
    clock.go.set()
    join_claim_threads(twitch)

    assert late_claims == [("drop-1", "instance-drop-1")]
    assert started == [RETRY_THREAD]
    after = observe(twitch, tmp_path)
    assert {drop_id: progress_of(row) for drop_id, row in after["file"].items()} == {
        "drop-1": ("captured", 10),
        "drop-2": ("captured", 10),
    }
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_retry_takes_the_report_order_lock_and_neither_claim_lock(
    monkeypatch, tmp_path
):
    # Written as the claim report writer writes a quest claim's rows: under
    # the report-order lock, and without the claim lock or the claim pass
    # lock, which a claim on another thread can be holding.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path)
    claim(twitch, drop)
    order_lock_free = []

    def probing_replace(source, target, *args, **kwargs):
        if str(target).endswith(REPORT_FILE):
            probe = threading.Thread(
                target=lambda: order_lock_free.append(
                    twitch.drop_report_order_lock.acquire(blocking=False)
                )
            )
            probe.start()
            probe.join(timeout=5)
        return replace(source, target, *args, **kwargs)

    monkeypatch.setattr(twitch_module.os, "replace", probing_replace)
    with twitch.claim_drop_lock, twitch.prompt_claim_pass_lock:
        clock.go.set()
        deadline = time.monotonic() + 10
        while kept(twitch) and time.monotonic() < deadline:
            time.sleep(0.01)
        written_while_held = kept(twitch) == []
    join_claim_threads(twitch)

    assert written_while_held
    assert order_lock_free == [False]
    assert progress_of(file_rows(tmp_path)["drop-1"]) == ("captured", 10)


class WatcherPasses:
    """The real minute watcher (send_minute_watched_events), its cycle and
    bonus poll stood in for, `passes` passes long."""

    def __init__(self, monkeypatch, twitch):
        self.twitch = twitch
        self.passes = 0
        self.limit = 0
        self.errors = []

        for name, stand_in in {
            "_send_minute_watched_cycle": lambda twitch, *args, **kwargs: None,
            "_poll_bonus_claims_without_push": lambda twitch, s, st, c: None,
            "_Twitch__chuncked_sleep": lambda twitch, seconds, chunk_size=3: (
                self.slept()
            ),
        }.items():
            monkeypatch.setattr(Twitch, name, stand_in)

    def slept(self):
        self.passes += 1
        if self.passes >= self.limit:
            self.twitch.running = False

    def run(self, passes):
        self.limit = passes
        self.twitch.running = True
        try:
            self.twitch.send_minute_watched_events([], priority=[])
        except BaseException as error:  # pragma: no cover - asserted empty
            self.errors.append(error)
        finally:
            # Not stopping the claim threads: running only says the
            # watcher's passes are done.
            self.twitch.running = True


def refuse_retry_threads(monkeypatch, times):
    """Thread.start refusing the retry thread `times` times, as at a thread
    limit (__start_drop_claim_thread catches the RuntimeError)."""
    refusals = [RETRY_THREAD] * times

    class RefusingThread(threading.Thread):
        def start(self):
            if self.name in refusals:
                refusals.remove(self.name)
                raise RuntimeError("can't start new thread")
            return super().start()

    monkeypatch.setattr(twitch_module, "Thread", RefusingThread)
    return refusals


def test_claim_kept_when_no_retry_thread_starts_gets_one_with_the_next_watcher_pass(
    monkeypatch, tmp_path, caplog
):
    # No thread could be started for the retry, and the try made on the
    # claim's own thread failed too: the minute watcher's next pass starts
    # the retry thread, which writes the row.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full"), OSError("full")])
    clock = RetryClock(twitch, tmp_path)
    refusals = refuse_retry_threads(monkeypatch, 1)
    started = record_started_threads(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=twitch_module.__name__):
        claim(twitch, drop)

    assert (refusals, len(replace.raised)) == ([], 2)
    assert kept(twitch) == ["drop-1"] and retry_thread_ended(twitch)
    assert progress_of(file_rows(tmp_path)["drop-1"]) == ("in_progress", 5)
    # Not the claim's outcome: Twitch accepted it.
    assert "the next claim pass will claim the drop" not in caplog.text
    assert "report rows are tried again after the next minute" in caplog.text

    watcher = WatcherPasses(monkeypatch, twitch)
    clock.go.set()
    with caplog.at_level(logging.ERROR, logger=twitch_module.__name__):
        watcher.run(1)
    join_claim_threads(twitch)

    assert watcher.errors == []
    assert "Exception raised in send minute watched" not in caplog.text
    assert started == [RETRY_THREAD, RETRY_THREAD]
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == [] and retry_thread_ended(twitch)


def test_watcher_pass_never_writes_or_waits_for_a_kept_claim(monkeypatch, tmp_path):
    # Another row's write holds the report-order lock on a stalled disk. A
    # watcher pass that can't start the retry thread either doesn't try the
    # write itself, so it doesn't wait.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full"), OSError("full")])
    RetryClock(twitch, tmp_path)
    refuse_retry_threads(monkeypatch, 2)
    started = record_started_threads(monkeypatch)
    claim(twitch, drop)
    assert kept(twitch) == ["drop-1"]
    watcher = WatcherPasses(monkeypatch, twitch)
    holding = threading.Event()
    release = threading.Event()

    def stalled_writer():
        with twitch.drop_report_order_lock:
            holding.set()
            release.wait(timeout=30)

    writer = threading.Thread(target=stalled_writer, daemon=True)
    writer.start()
    watching = threading.Thread(target=watcher.run, args=(2,), daemon=True)
    try:
        assert holding.wait(timeout=5)
        watching.start()
        watching.join(timeout=5)
        finished_meanwhile = not watching.is_alive()
    finally:
        release.set()
    writer.join(timeout=5)
    watching.join(timeout=5)

    assert finished_meanwhile and watcher.errors == []
    assert watcher.passes == 2
    # Asked on the first pass (refused), started on the second.
    assert started == [RETRY_THREAD, RETRY_THREAD, RETRY_THREAD]
    assert len(replace.raised) == 2
    twitch.drop_claim_stop_event.go.set()
    join_claim_threads(twitch)
    assert kept(twitch) == []


def test_shutdown_tries_a_claim_no_retry_thread_got_to(monkeypatch, tmp_path):
    # No retry thread could be started and the try on the claim's thread
    # failed; the disk recovers before any watcher pass. Shutdown, once it
    # has joined the claim threads, gives the claim its try.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch, [OSError("disk full"), OSError("full")])
    clock = RetryClock(twitch, tmp_path)
    refuse_retry_threads(monkeypatch, 1)
    claim(twitch, drop)
    assert kept(twitch) == ["drop-1"] and retry_thread_ended(twitch)

    twitch.running = False
    assert twitch.join_drop_claim_workers(timeout=10) == []

    assert clock.stopped and len(replace.raised) == 2
    after = observe(twitch, tmp_path)
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == []


def test_claim_still_failing_at_the_stop_gets_one_try_whatever_comes_after(
    monkeypatch, tmp_path
):
    # The retry thread's try at the stop fails for the first claim; a claim
    # answered after the stop is kept meanwhile and gets its own try. The
    # first is not tried again for it, nor by shutdown's join: one try per
    # claim after the stop, so a disk that keeps failing doesn't eat up
    # shutdown's time.
    twitch = report_twitch(monkeypatch, tmp_path)
    first, second = make_drop("drop-1"), make_drop("drop-2")
    save_progress(twitch, first)
    save_progress(twitch, second)
    replace = FailingReplace(monkeypatch, [OSError("disk full")])
    clock = RetryClock(twitch, tmp_path, stop_after=0)
    real_note = Twitch._Twitch__note_claim_rows
    late_claims = []
    retried = []

    def note_then_a_late_claim(self, claim_rows, written, retry=False):
        real_note(self, claim_rows, written, retry)
        if retry:
            retried.append((claim_rows["key"][0], written))
        if retry and not late_claims:
            late_claims.append(claim_rows["key"])
            replace.fail(OSError("disk full"))
            clock.stopped = False
            claim(twitch, second)

    def answered_after_the_stop(instance_id):
        clock.stopped = True
        return SimpleNamespace(status="ELIGIBLE_FOR_ALL", errors=[])

    monkeypatch.setattr(Twitch, "_Twitch__note_claim_rows", note_then_a_late_claim)
    claim(twitch, first)
    twitch.gql = SimpleNamespace(claim_drop_rewards=answered_after_the_stop)
    # The first claim's try at the stop fails.
    replace.fail(OSError("still full"))
    clock.go.set()
    join_claim_threads(twitch)
    twitch.running = False
    assert twitch.join_drop_claim_workers(timeout=10) == []

    assert retried == [("drop-1", False), ("drop-2", True)]
    after = observe(twitch, tmp_path)
    assert {drop_id: progress_of(row) for drop_id, row in after["file"].items()} == {
        "drop-1": ("in_progress", 5),
        "drop-2": ("captured", 10),
    }
    assert after["kept"] == ["drop-1"] and retry_thread_ended(twitch)
