"""A claimed drop's Drops report rows that could not be written are written
again with the next campaign sync pass (#708).

Twitch accepting a claim is the one moment the claim path writes the drop's
row as captured; nothing else usually writes a claimed drop's row again, so
a write that fails there (a full or failing disk, the file locked on
Windows) used to leave the file with the older, often in-progress, row for
good. These tests run the real claim, the real Drops report writer over a
real file, and the real campaign sync loop (its Twitch requests stood in
for), failing the file's replace as a disk does.
"""

import importlib
import json
import logging
import threading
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
    tmp_path the real way."""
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
    data = json.loads((tmp_path / REPORT_FILE).read_text())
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


class FailingReplace:
    """os.replace failing onto the Drops report file with each error in
    `errors`, in order, then replacing it."""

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
        if str(target).endswith(REPORT_FILE) and self.errors:
            error = self.errors.pop(0)
            self.raised.append(error)
            raise error
        return self.real_replace(source, target, *args, **kwargs)


class SyncPasses:
    """The real campaign sync thread (sync_campaigns), a pass at a time,
    with what it asks of Twitch stood in for. `claims[n]` runs as pass n's
    inventory claim step (the first pass is 0), and `between[n]` once pass
    n has ended; after each pass, `seen` gets the drop rows in the file and
    in memory and the claims kept to be written again."""

    def __init__(self, monkeypatch, twitch, tmp_path):
        self.twitch = twitch
        self.tmp_path = tmp_path
        self.passes = 0
        self.limit = 0
        self.claims = {}
        self.between = {}
        self.seen = []
        twitch.running = True
        twitch.prompt_claim_pass_lock = threading.Lock()

        def claim_step(twitch):
            self.claims.get(self.passes, lambda: None)()

        def dashboard(twitch):
            twitch_module._drops_dashboard_state.unavailable = False
            return []

        for name, stand_in in {
            "claim_all_drops_from_inventory": claim_step,
            "_Twitch__get_drops_dashboard": dashboard,
            "_Twitch__get_campaigns_details": lambda twitch, *a, **k: [],
            "_Twitch__note_listings": lambda twitch, listings: None,
            "_Twitch__watch_reward_campaigns": lambda twitch: {},
            "_Twitch__add_opened_watch_reward_drops": lambda twitch, c, r: c,
            "_Twitch__quest_named_closed": lambda twitch, campaign_id: False,
            "_Twitch__follow_quest_lanes": lambda twitch: None,
            "_Twitch__sync_drop_progress": lambda twitch, campaigns, s, r, last, step: (
                campaigns,
                last,
                step,
            ),
            "_Twitch__chuncked_sleep": lambda twitch, seconds, chunk_size=3: (
                self.slept()
            ),
        }.items():
            monkeypatch.setattr(Twitch, name, stand_in)

    def observe(self):
        report = self.tmp_path / REPORT_FILE
        return {
            "file": file_rows(self.tmp_path) if report.exists() else {},
            "memory": memory_rows(self.twitch),
            "kept": kept(self.twitch),
        }

    def slept(self):
        self.seen.append(self.observe())
        self.between.get(self.passes, lambda: None)()
        self.passes += 1
        if self.passes >= self.limit:
            self.twitch.running = False

    def run(self, passes):
        self.limit = passes
        self.twitch.sync_campaigns([])
        return self


def no_pass_errors(caplog):
    # The loop logs and goes on: a wrong stand-in would read as "nothing
    # was retried".
    assert "syncing inventory" not in caplog.text


@pytest.mark.parametrize(
    "error", [OSError(28, "No space left on device"), ValueError("bad value")]
)
def test_claim_row_that_could_not_be_written_is_written_with_the_next_pass(
    monkeypatch, tmp_path, caplog, error
):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        replace.fail(error)
        claim(twitch, drop)

    loop.claims[0] = claim_on_a_failing_disk

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    assert replace.raised == [error]
    first, second = loop.seen
    # The claim's write failed: the file keeps the row from before it, and
    # the report in memory has it captured. The next pass writes it.
    assert progress_of(first["file"]["drop-1"]) == ("in_progress", 5)
    assert progress_of(first["memory"]["drop-1"]) == ("captured", 10)
    assert progress_of(second["file"]["drop-1"]) == ("captured", 10)
    assert second["file"]["drop-1"] == second["memory"]["drop-1"]
    # Kept for that pass, and no longer once written.
    assert first["kept"] == ["drop-1"]
    assert "trying again with the next pass" in caplog.text
    assert second["kept"] == []


def test_claim_row_write_failing_again_is_kept_for_the_pass_after(
    monkeypatch, tmp_path, caplog
):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        replace.fail(OSError("disk full"), OSError("still full"))
        claim(twitch, drop)

    loop.claims[0] = claim_on_a_failing_disk

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(3)

    no_pass_errors(caplog)
    assert len(replace.raised) == 2
    states = [(progress_of(seen["file"]["drop-1"]), seen["kept"]) for seen in loop.seen]
    assert states == [
        (("in_progress", 5), ["drop-1"]),
        (("in_progress", 5), ["drop-1"]),
        (("captured", 10), []),
    ]
    assert caplog.text.count("trying again with the next pass") == 2


def test_claim_row_write_failing_unexpectedly_is_not_tried_again(
    monkeypatch, tmp_path, caplog
):
    # Only errors another try can get past are kept for one; anything else
    # is logged, as before.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claim_with_an_unexpected_error():
        replace.fail(RuntimeError("unexpected"))
        claim(twitch, drop)

    loop.claims[0] = claim_with_an_unexpected_error

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    assert [seen["kept"] for seen in loop.seen] == [[], []]
    assert [progress_of(seen["file"]["drop-1"]) for seen in loop.seen] == [
        ("in_progress", 5),
        ("in_progress", 5),
    ]
    assert "Unable to save a claimed drop to the Drops data" in caplog.text
    assert "trying again with the next pass" not in caplog.text


def test_quest_claim_rows_written_after_the_claim_are_retried_too(
    monkeypatch, tmp_path, caplog
):
    # A quest claim's rows are written by the claim report writer, after the
    # claim pass moves on (defer_report, #377); made to write them at once.
    twitch = report_twitch(monkeypatch, tmp_path)
    monkeypatch.setattr(
        Twitch,
        "_Twitch__start_drop_claim_thread",
        lambda self, target, name, args=(): False,
    )
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def deferred_claim_on_a_failing_disk():
        replace.fail(OSError("disk full"))
        claim(twitch, drop, defer_report=True)

    loop.claims[0] = deferred_claim_on_a_failing_disk

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    assert len(replace.raised) == 1
    first, second = loop.seen
    assert progress_of(first["file"]["drop-1"]) == ("in_progress", 5)
    assert progress_of(second["file"]["drop-1"]) == ("captured", 10)
    assert (first["kept"], second["kept"]) == (["drop-1"], [])


def test_claims_kept_for_a_retry_are_bounded(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(Twitch, "DROP_CLAIM_UNWRITTEN_LIMIT", 2, raising=False)
    twitch = report_twitch(monkeypatch, tmp_path)
    drops = [make_drop(f"drop-{number}") for number in (1, 2, 3)]
    for drop in drops:
        save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claims_on_a_failing_disk():
        for drop in drops:
            replace.fail(OSError("disk full"))
            claim(twitch, drop)

    loop.claims[0] = claims_on_a_failing_disk

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    first, second = loop.seen
    # The oldest is given up on, and said so.
    assert {drop_id: progress_of(row) for drop_id, row in second["file"].items()} == {
        "drop-1": ("in_progress", 5),
        "drop-2": ("captured", 10),
        "drop-3": ("captured", 10),
    }
    assert first["kept"] == ["drop-2", "drop-3"]
    assert "Giving up on writing claimed drop drop-1" in caplog.text
    assert second["kept"] == []


def test_retry_never_puts_back_an_older_copy_of_the_captured_row(
    monkeypatch, tmp_path, caplog
):
    # Between the failed write and its retry, the minute watcher writes its
    # older copy of the drop (in progress, fewer minutes), and that write
    # fails too. The report in memory keeps the captured row throughout, and
    # the retry writes that row, not the watcher's.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        replace.fail(OSError("disk full"))
        claim(twitch, drop)

    watched = []

    def watcher_writes_its_older_copy():
        replace.fail(OSError("disk full"))
        with pytest.raises(OSError):
            save_progress(twitch, make_drop(minutes=7))
        watched.append(memory_rows(twitch)["drop-1"])

    loop.claims[0] = claim_on_a_failing_disk
    loop.between[0] = watcher_writes_its_older_copy

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    assert len(replace.raised) == 2
    first, second = loop.seen
    assert progress_of(first["memory"]["drop-1"]) == ("captured", 10)
    assert [progress_of(row) for row in watched] == [("captured", 10)]
    assert progress_of(second["memory"]["drop-1"]) == ("captured", 10)
    assert second["file"]["drop-1"] == second["memory"]["drop-1"]
    assert second["memory"]["drop-1"]["x"] >= first["memory"]["drop-1"]["x"]
    assert second["kept"] == []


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


@pytest.mark.parametrize("newer_write_fails", [False, True])
def test_retry_keeps_a_newer_captured_row_of_the_drop(
    monkeypatch, tmp_path, caplog, newer_write_fails
):
    # Twitch accepted the claim while the drop read 5 of its 10 minutes, and
    # the claim's write failed. An inventory sync then stores the claimed
    # drop with all its minutes (and its own write may fail too). The retry
    # must bring the file up to that row, not put the claim's 5 minutes
    # back in memory and the file.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop(minutes=5)
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def lagging_claim_on_a_failing_disk():
        replace.fail(OSError("disk full"))
        claim(twitch, drop, earned=False)

    def inventory_reads_it_claimed():
        if newer_write_fails:
            replace.fail(OSError("disk full"))
            with pytest.raises(OSError):
                inventory_snapshot(twitch, 10)
        else:
            inventory_snapshot(twitch, 10)

    loop.claims[0] = lagging_claim_on_a_failing_disk
    loop.between[0] = inventory_reads_it_claimed

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    first, second = loop.seen
    assert progress_of(first["memory"]["drop-1"]) == ("captured", 5)
    assert progress_of(second["memory"]["drop-1"]) == ("captured", 10)
    assert second["file"]["drop-1"] == second["memory"]["drop-1"]
    assert second["kept"] == []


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
    loop = SyncPasses(monkeypatch, twitch, tmp_path)
    # Accepted with lagging minutes when a newer row follows.
    loop.claims[0] = lambda: claim(twitch, drop, earned=newer_row is None)
    before_retry = {}

    def inventory_reads_it_claimed():
        if newer_row == "write fails":
            replace.fail(OSError("disk full"))
            with pytest.raises(OSError):
                inventory_snapshot(twitch, 10)
        elif newer_row == "written":
            inventory_snapshot(twitch, 10)
        before_retry.update(loop.observe(), replaces=replace.calls)

    loop.between[0] = inventory_reads_it_claimed

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    no_pass_errors(caplog)
    assert refused == [True]
    first, second = loop.seen
    assert progress_of(first["memory"]["drop-1"]) == ("in_progress", 5)
    # The retry changed neither memory nor the file, and wrote nothing.
    assert second["memory"] == before_retry["memory"]
    assert second["file"] == before_retry["file"]
    assert replace.calls == before_retry["replaces"]
    assert (first["kept"], second["kept"]) == (["drop-1"], [])
    assert "the report holds no captured row of it" in caplog.text


class WatcherPasses:
    """The real minute watcher (send_minute_watched_events) with no
    campaign sync thread, its cycle and bonus poll stood in for; `claims[n]`
    runs as pass n's cycle, and `seen` gets the report after each pass."""

    def __init__(self, monkeypatch, twitch, tmp_path):
        self.twitch = twitch
        self.tmp_path = tmp_path
        self.passes = 0
        self.limit = 0
        self.claims = {}
        self.seen = []
        twitch.running = True

        def cycle(twitch, *args, **kwargs):
            self.claims.get(self.passes, lambda: None)()

        for name, stand_in in {
            "_send_minute_watched_cycle": cycle,
            "_poll_bonus_claims_without_push": lambda twitch, s, st, c: None,
            "_Twitch__chuncked_sleep": lambda twitch, seconds, chunk_size=3: (
                self.slept()
            ),
        }.items():
            monkeypatch.setattr(Twitch, name, stand_in)

    def observe(self):
        return {"file": file_rows(self.tmp_path), "kept": kept(self.twitch)}

    def slept(self):
        self.seen.append(self.observe())
        self.passes += 1
        if self.passes >= self.limit:
            self.twitch.running = False

    def run(self, passes):
        self.limit = passes
        self.twitch.send_minute_watched_events([], priority=[])
        return self


def test_minute_watcher_retries_claim_rows_when_no_campaign_sync_runs(
    monkeypatch, tmp_path, caplog
):
    # A quest can be claimed by the category evaluation while no campaign
    # sync thread runs (no channel loaded with claim_drops): the minute
    # watcher, which always runs, writes the claim's rows with its next
    # pass.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = WatcherPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        replace.fail(OSError("disk full"))
        claim(twitch, drop)

    loop.claims[0] = claim_on_a_failing_disk

    with caplog.at_level(logging.DEBUG, logger=twitch_module.__name__):
        loop.run(2)

    assert "Exception raised in send minute watched" not in caplog.text
    assert len(replace.raised) == 1
    states = [(progress_of(seen["file"]["drop-1"]), seen["kept"]) for seen in loop.seen]
    # Written in the pass of the claim: the retry runs after the cycle.
    assert states == [(("captured", 10), []), (("captured", 10), [])]


def test_minute_watcher_tries_claim_rows_once_more_as_it_ends(monkeypatch, tmp_path):
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = WatcherPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        # The pass's own retry fails too.
        replace.fail(OSError("disk full"), OSError("still full"))
        claim(twitch, drop)

    loop.claims[0] = claim_on_a_failing_disk
    loop.run(1)

    assert len(replace.raised) == 2
    [last_pass] = loop.seen
    assert progress_of(last_pass["file"]["drop-1"]) == ("in_progress", 5)
    after = loop.observe()
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == []


def test_minute_watcher_pass_with_nothing_to_retry_takes_no_report_lock(
    monkeypatch, tmp_path
):
    # Another row's write can hold the report-order lock on a stalled disk:
    # with no claim to write again, the watcher's pass doesn't wait for it.
    twitch = report_twitch(monkeypatch, tmp_path)
    save_progress(twitch, make_drop())
    loop = WatcherPasses(monkeypatch, twitch, tmp_path)
    holding = threading.Event()
    release = threading.Event()

    def stalled_writer():
        with twitch.drop_report_order_lock:
            holding.set()
            release.wait(timeout=30)

    writer = threading.Thread(target=stalled_writer, daemon=True)
    writer.start()
    watcher = threading.Thread(target=loop.run, args=(2,), daemon=True)
    try:
        assert holding.wait(timeout=5)
        watcher.start()
        watcher.join(timeout=5)
        finished_meanwhile = not watcher.is_alive()
    finally:
        release.set()
    writer.join(timeout=5)
    watcher.join(timeout=5)
    assert finished_meanwhile
    assert loop.passes == 2


def test_claim_rows_are_tried_once_more_as_the_sync_thread_ends(monkeypatch, tmp_path):
    # The sync thread ends as the miner stops, and shutdown waits for it: a
    # claim of its last pass whose rows could not be written gets one more
    # try then.
    twitch = report_twitch(monkeypatch, tmp_path)
    drop = make_drop()
    save_progress(twitch, drop)
    replace = FailingReplace(monkeypatch)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)

    def claim_on_a_failing_disk():
        replace.fail(OSError("disk full"))
        claim(twitch, drop)

    loop.claims[0] = claim_on_a_failing_disk
    loop.run(1)

    [last_pass] = loop.seen
    assert progress_of(last_pass["file"]["drop-1"]) == ("in_progress", 5)
    after = loop.observe()
    assert progress_of(after["file"]["drop-1"]) == ("captured", 10)
    assert after["kept"] == []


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
    claim(twitch, drop)
    assert progress_of(file_rows(tmp_path)["drop-1"]) == ("in_progress", 5)

    order_lock_free = []
    real_replace = replace.real_replace

    def recording_replace(source, target, *args, **kwargs):
        if str(target).endswith(REPORT_FILE):
            probe = threading.Thread(
                target=lambda: order_lock_free.append(
                    twitch.drop_report_order_lock.acquire(blocking=False)
                )
            )
            probe.start()
            probe.join(timeout=5)
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(twitch_module.os, "replace", recording_replace)
    loop = SyncPasses(monkeypatch, twitch, tmp_path)
    twitch.running = False
    errors = []

    def sync_thread():
        try:
            twitch.sync_campaigns([])
        except BaseException as error:  # pragma: no cover - reported below
            errors.append(error)

    with twitch.claim_drop_lock, twitch.prompt_claim_pass_lock:
        thread = threading.Thread(target=sync_thread, daemon=True)
        thread.start()
        thread.join(timeout=10)
        finished_while_held = not thread.is_alive()

    thread.join(timeout=10)
    assert errors == []
    assert finished_while_held
    assert order_lock_free == [False]
    assert progress_of(loop.observe()["file"]["drop-1"]) == ("captured", 10)
    assert kept(twitch) == []
