"""Request ids of the Config tab's /config writes (config_requests.py, #487)."""

import threading

import pytest
from flask import Flask

import TwitchChannelPointsMiner.classes.AnalyticsServer as analytics_server
from TwitchChannelPointsMiner import config_requests
from TwitchChannelPointsMiner.classes.AnalyticsServer import web_config
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.config_requests import ConfigRequestRegistry
from tests.test_web_config import write_config

ADD_THREE = {"action": "add", "kind": "streamers", "value": "three"}
JOIN_TIMEOUT = 10


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# The registry


def _finish_writes(registry, prefix, count, status=config_requests.APPLIED):
    for number in range(count):
        request_id = f"{prefix}-{number}"
        assert registry.receive(request_id) is None
        registry.finish(request_id, status)


def test_registry_keeps_at_most_max_ids_and_evicts_the_oldest():
    registry = ConfigRequestRegistry(max_ids=3, clock=FakeClock())
    _finish_writes(registry, "request", 5)
    assert len(registry) == 3
    # The two oldest are forgotten, so their ids count as new again.
    assert registry.receive("request-0") is None
    assert registry.receive("request-4") == config_requests.APPLIED


def test_writes_in_flight_are_never_evicted():
    registry = ConfigRequestRegistry(max_ids=3, clock=FakeClock())
    for number in range(5):
        assert registry.receive(f"request-{number}") is None
    assert len(registry) == 5
    for number in range(5):
        assert registry.receive(f"request-{number}") == config_requests.RECEIVED


def test_registry_forgets_ids_after_the_ttl():
    clock = FakeClock()
    registry = ConfigRequestRegistry(ttl_seconds=60, clock=clock)
    registry.receive("request-old")
    registry.finish("request-old", config_requests.APPLIED)
    clock.now += 30
    registry.receive("request-new")
    clock.now += 31
    assert registry.receive("request-other") is None
    assert len(registry) == 2
    assert registry.receive("request-old") is None
    assert registry.receive("request-new") == config_requests.RECEIVED


def test_the_default_bound_is_documented_in_the_module():
    registry = ConfigRequestRegistry()
    assert registry.max_ids == config_requests.MAX_REQUEST_IDS == 256
    assert registry.ttl_seconds == config_requests.REQUEST_ID_TTL_SECONDS == 600


def test_a_cancelled_id_stays_cancelled():
    registry = ConfigRequestRegistry(clock=FakeClock())
    registry.receive("request-1")
    outcome = registry.settle("request-1")
    assert outcome == {"id": "request-1", "status": "cancelled", "error": None}
    registry.finish("request-1", config_requests.APPLIED)
    assert registry.cancelled("request-1") is True
    assert registry.receive("request-1") == config_requests.CANCELLED


def test_an_id_never_seen_is_unknown_soon_after_a_start_and_cancelled_later():
    clock = FakeClock()
    registry = ConfigRequestRegistry(clock=clock)
    # The process before this one may have applied it.
    assert registry.settle("request-1")["status"] == config_requests.UNKNOWN
    clock.now += config_requests.RESTART_UNCERTAIN_SECONDS
    assert registry.settle("request-2")["status"] == config_requests.CANCELLED
    # Either way a POST arriving now is refused.
    assert registry.receive("request-1") == config_requests.CANCELLED
    assert registry.receive("request-2") == config_requests.CANCELLED


def _past_the_start(clock):
    clock.now += config_requests.RESTART_UNCERTAIN_SECONDS + 1


def test_a_cancelled_write_in_flight_survives_eviction_and_the_ttl():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _past_the_start(clock)
    assert registry.receive("request-queued") is None
    assert registry.settle("request-queued")["status"] == config_requests.CANCELLED
    # Fill the finished store many times over, and let the TTL pass.
    _finish_writes(registry, "other", 10)
    clock.now += 600
    _finish_writes(registry, "later", 10)
    assert registry.cancelled("request-queued") is True
    assert registry.receive("request-queued") == config_requests.CANCELLED
    # Once the write gives up, it is remembered as cancelled.
    registry.finish("request-queued", config_requests.FAILED, "x")
    assert registry.cancelled("request-queued") is True
    assert registry.settle("request-queued") == {
        "id": "request-queued",
        "status": "cancelled",
        "error": None,
    }


def test_finishing_again_never_brings_back_an_evicted_outcome():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, clock=clock)
    _past_the_start(clock)
    _finish_writes(registry, "applied", 1)
    # Other writes push applied-0 out before its handler's cleanup runs.
    _finish_writes(registry, "burst", 3)
    registry.finish("applied-0", config_requests.FAILED, "x")
    # Not recorded as failed: the reload can't tell, so it says unknown.
    assert registry.settle("applied-0") == {
        "id": "applied-0",
        "status": "unknown",
        "error": None,
    }


def test_finishing_an_id_that_is_not_in_flight_records_nothing():
    registry = ConfigRequestRegistry(clock=FakeClock())
    registry.finish("request-unseen", config_requests.APPLIED)
    assert len(registry) == 0
    assert registry.receive("request-unseen") is None


def test_an_id_that_never_called_receive_counts_as_cancelled():
    registry = ConfigRequestRegistry(clock=FakeClock())
    assert registry.cancelled("request-unseen") is True


def test_an_applied_write_evicted_by_count_is_unknown_and_never_applied_again():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, clock=clock)
    _past_the_start(clock)
    _finish_writes(registry, "applied", 1)
    _finish_writes(registry, "burst", 3)
    # applied-0 was pushed out minutes after it applied: it may be the write
    # the reload names, so the reload can't say it was cancelled.
    outcome = registry.settle("applied-0")
    assert outcome == {"id": "applied-0", "status": "unknown", "error": None}
    # A late POST with that id is still refused.
    assert registry.receive("applied-0") == config_requests.CANCELLED
    # Asking again gives the same answer.
    assert registry.settle("applied-0")["status"] == config_requests.UNKNOWN


def test_the_eviction_window_passing_makes_unseen_ids_cancelled_again():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, clock=clock)
    _past_the_start(clock)
    _finish_writes(registry, "burst", 4)
    assert registry.settle("request-a")["status"] == config_requests.UNKNOWN
    clock.now += config_requests.RESTART_UNCERTAIN_SECONDS - 1
    assert registry.settle("request-b")["status"] == config_requests.UNKNOWN
    clock.now += 2
    assert registry.settle("request-c")["status"] == config_requests.CANCELLED
    for request_id in ("request-a", "request-b", "request-c"):
        assert registry.receive(request_id) == config_requests.CANCELLED


def test_writes_forgotten_by_age_leave_unseen_ids_cancelled():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _finish_writes(registry, "old", 3)
    _past_the_start(clock)
    _finish_writes(registry, "new", 1)
    assert len(registry) == 1
    assert registry.receive("old-0") is None
    assert registry.settle("request-unseen")["status"] == config_requests.CANCELLED


def test_a_full_tombstone_store_reports_unknown_and_records_nothing():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _past_the_start(clock)
    for number in range(3):
        outcome = registry.settle(f"tomb-{number}")
        assert outcome["status"] == config_requests.CANCELLED
    assert registry.settle("tomb-extra") == {
        "id": "tomb-extra",
        "status": "unknown",
        "error": None,
    }
    assert len(registry) == 3
    # Unexpired tombstones were kept: their POSTs are still refused.
    for number in range(3):
        assert registry.receive(f"tomb-{number}") == config_requests.CANCELLED
    # Nothing was recorded for the extra one, so its POST may be applied.
    assert registry.receive("tomb-extra") is None


def test_tombstones_are_forgotten_after_the_ttl():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _past_the_start(clock)
    for number in range(3):
        registry.settle(f"tomb-{number}")
    clock.now += 61
    # Room again: a new tombstone is recorded.
    assert registry.settle("tomb-new")["status"] == config_requests.CANCELLED
    assert registry.receive("tomb-new") == config_requests.CANCELLED
    assert registry.receive("tomb-0") is None


def test_finishing_and_reloading_do_not_evict_tombstones():
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _past_the_start(clock)
    registry.settle("tomb-0")
    _finish_writes(registry, "burst", 10)
    assert registry.receive("tomb-0") == config_requests.CANCELLED


def test_wait_wakes_when_the_id_finishes():
    registry = ConfigRequestRegistry()
    registry.receive("request-1")
    woke = threading.Event()

    def waiter():
        registry.wait("request-1", 30)
        woke.set()

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    assert not woke.wait(0.05)
    registry.finish("request-1", config_requests.REFUSED, "No.")
    thread.join(JOIN_TIMEOUT)
    assert woke.is_set()
    assert registry.settle("request-1") == {
        "id": "request-1",
        "status": "refused",
        "error": "No.",
    }


def test_wait_gives_up_after_its_timeout():
    registry = ConfigRequestRegistry()
    registry.receive("request-1")
    registry.wait("request-1", 0.01)
    assert registry.cancelled("request-1") is False


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("abcdefgh", True),
        ("0f3c-91_ab", True),
        ("a" * 64, True),
        ("abcdefg", False),
        ("a" * 65, False),
        ("abc def gh", False),
        ("abcdefgh\n", False),
        ("ábcdefgh", False),
        (None, False),
    ],
)
def test_request_ids_are_short_safe_strings(value, valid):
    assert config_requests.valid_request_id(value) is valid


# The /config endpoint


@pytest.fixture
def server(tmp_path, monkeypatch):
    config = tmp_path / "config.py"
    write_config(config)
    monkeypatch.setattr(Settings, "config_path", str(tmp_path), raising=False)
    registry = ConfigRequestRegistry()
    monkeypatch.setattr(config_requests, "CONFIG_REQUESTS", registry)
    # Not just started, so an id never seen is cancelled, not unknown.
    monkeypatch.setattr(config_requests, "RESTART_UNCERTAIN_SECONDS", 0)
    app = Flask(__name__)

    def post(payload, request_id=None):
        headers = {}
        if request_id is not None:
            headers[config_requests.REQUEST_ID_HEADER] = request_id
        with app.test_request_context(
            "/config", method="POST", json=payload, headers=headers
        ):
            return web_config()

    def get(request_id=None):
        query = {} if request_id is None else {"request_id": request_id}
        with app.test_request_context("/config", method="GET", query_string=query):
            return web_config()

    return {"config": config, "registry": registry, "post": post, "get": get}


def _usernames(data):
    return [streamer["username"] for streamer in data["streamers"]]


def _blocked_before_the_mutex(monkeypatch, registry):
    """Makes the next POST stop after recording its id, before it takes
    CONFIG_FILE_MUTEX, as one still queued in the HTTP server would be."""
    received = threading.Event()
    release = threading.Event()
    original = registry.receive

    def receive(request_id):
        result = original(request_id)
        received.set()
        assert release.wait(JOIN_TIMEOUT)
        return result

    monkeypatch.setattr(registry, "receive", receive)
    return received, release


def _run(target, *args):
    result = {}

    def run():
        result["response"] = target(*args)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def test_post_and_get_without_a_request_id_work_as_before(server):
    response = server["get"]()
    assert response.status_code == 200
    assert "request" not in response.get_json()

    response = server["post"](ADD_THREE)
    assert response.status_code == 200
    assert "three" in _usernames(response.get_json())
    assert "request" not in response.get_json()
    assert len(server["registry"]) == 0


def test_a_post_with_an_id_records_applied(server):
    response = server["post"](ADD_THREE, "request-applied")
    assert response.status_code == 200
    assert "three" in _usernames(response.get_json())
    response = server["get"]("request-applied")
    assert response.get_json()["request"] == {
        "id": "request-applied",
        "status": "applied",
        "error": None,
    }


def test_a_post_with_an_id_records_refused(server):
    response = server["post"]({"action": "nonsense"}, "request-refused")
    assert response.status_code == 400
    error = response.get_json()["error"]
    outcome = server["get"]("request-refused").get_json()["request"]
    assert outcome == {"id": "request-refused", "status": "refused", "error": error}


def test_a_post_with_an_id_records_failed(server, monkeypatch):
    def broken(config_file, payload):
        raise OSError("disk gone")

    monkeypatch.setattr(analytics_server, "update_managed_web_config", broken)
    response = server["post"](ADD_THREE, "request-failed")
    assert response.status_code == 500
    outcome = server["get"]("request-failed").get_json()["request"]
    assert outcome == {
        "id": "request-failed",
        "status": "failed",
        "error": "Unable to access configuration.",
    }


@pytest.mark.parametrize("error", [OSError("disk gone"), TypeError("bad value")])
def test_a_failed_write_is_recorded_before_the_mutex_is_released(
    server, monkeypatch, error
):
    """A reload whose wait ran out takes CONFIG_FILE_MUTEX as soon as the
    failed write lets go of it: the write must already be recorded failed,
    not left in flight for that reload to cancel."""
    registry = server["registry"]
    mutex = analytics_server.CONFIG_FILE_MUTEX
    settled = []

    class ReloadRightAfterRelease:
        def __enter__(self):
            return mutex.__enter__()

        def __exit__(self, *exc_info):
            result = mutex.__exit__(*exc_info)
            # What the expired reload's settle() sees next.
            with mutex:
                settled.append(registry.settle("request-race"))
            return result

    def broken(config_file, payload):
        raise error

    monkeypatch.setattr(analytics_server, "update_managed_web_config", broken)
    monkeypatch.setattr(
        analytics_server, "CONFIG_FILE_MUTEX", ReloadRightAfterRelease()
    )
    response = server["post"](ADD_THREE, "request-race")
    assert response.status_code == 500
    failed = {
        "id": "request-race",
        "status": "failed",
        "error": "Unable to access configuration.",
    }
    assert settled == [failed]
    monkeypatch.setattr(analytics_server, "CONFIG_FILE_MUTEX", mutex)
    assert server["get"]("request-race").get_json()["request"] == failed


@pytest.mark.parametrize("request_id", ["short", "has space!", "x" * 65])
def test_an_invalid_request_id_is_refused(server, request_id):
    before = server["config"].read_bytes()
    for response in (server["post"](ADD_THREE, request_id), server["get"](request_id)):
        assert response.status_code == 400
        assert response.get_json() == {"error": "Invalid configuration request id."}
    assert server["config"].read_bytes() == before
    assert len(server["registry"]) == 0


def test_a_reused_request_id_is_not_applied_again(server):
    assert server["post"](ADD_THREE, "request-reused").status_code == 200
    after_first = server["config"].read_bytes()
    response = server["post"](
        {"action": "add", "kind": "streamers", "value": "four"}, "request-reused"
    )
    assert response.status_code == 409
    assert "already sent" in response.get_json()["error"]
    assert server["config"].read_bytes() == after_first
    outcome = server["get"]("request-reused").get_json()["request"]
    assert outcome["status"] == "applied"


def test_the_reload_waits_for_a_post_queued_before_the_mutex(server, monkeypatch):
    registry = server["registry"]
    received, release = _blocked_before_the_mutex(monkeypatch, registry)
    posting, posted = _run(server["post"], ADD_THREE, "request-queued")
    assert received.wait(JOIN_TIMEOUT)

    waiting = threading.Event()
    original_wait = registry.wait

    def wait(request_id, timeout):
        waiting.set()
        return original_wait(request_id, timeout)

    monkeypatch.setattr(registry, "wait", wait)
    getting, got = _run(server["get"], "request-queued")
    assert waiting.wait(JOIN_TIMEOUT)
    # The reload waits for the write rather than reading config.py now.
    getting.join(0.05)
    assert getting.is_alive()

    release.set()
    posting.join(JOIN_TIMEOUT)
    getting.join(JOIN_TIMEOUT)
    assert not posting.is_alive() and not getting.is_alive()
    assert posted["response"].status_code == 200
    data = got["response"].get_json()
    assert data["request"] == {
        "id": "request-queued",
        "status": "applied",
        "error": None,
    }
    assert "three" in _usernames(data)


def test_the_reload_waits_for_a_write_holding_the_mutex(server, monkeypatch):
    from TwitchChannelPointsMiner.config_editor import CONFIG_FILE_MUTEX

    registry = server["registry"]
    holding = threading.Event()
    release = threading.Event()
    original_update = analytics_server.update_managed_web_config

    def slow_update(config_file, payload):
        with CONFIG_FILE_MUTEX:
            holding.set()
            assert release.wait(JOIN_TIMEOUT)
            return original_update(config_file, payload)

    monkeypatch.setattr(analytics_server, "update_managed_web_config", slow_update)
    posting, posted = _run(server["post"], ADD_THREE, "request-writing")
    assert holding.wait(JOIN_TIMEOUT)
    getting, got = _run(server["get"], "request-writing")
    getting.join(0.05)
    assert getting.is_alive()
    release.set()
    posting.join(JOIN_TIMEOUT)
    getting.join(JOIN_TIMEOUT)
    assert posted["response"].status_code == 200
    data = got["response"].get_json()
    assert data["request"]["status"] == "applied"
    assert "three" in _usernames(data)
    assert registry.cancelled("request-writing") is False


def test_a_post_still_queued_when_the_reload_gives_up_is_never_applied(
    server, monkeypatch
):
    monkeypatch.setattr(config_requests, "OUTCOME_WAIT_SECONDS", 0.05)
    before = server["config"].read_bytes()
    received, release = _blocked_before_the_mutex(monkeypatch, server["registry"])
    posting, posted = _run(server["post"], ADD_THREE, "request-late")
    assert received.wait(JOIN_TIMEOUT)

    response = server["get"]("request-late")
    data = response.get_json()
    assert data["request"] == {
        "id": "request-late",
        "status": "cancelled",
        "error": None,
    }
    assert "three" not in _usernames(data)

    release.set()
    posting.join(JOIN_TIMEOUT)
    assert not posting.is_alive()
    assert posted["response"].status_code == 409
    assert "stopped waiting" in posted["response"].get_json()["error"]
    assert server["config"].read_bytes() == before


def test_a_post_arriving_after_the_reload_gave_up_is_refused(server, monkeypatch):
    monkeypatch.setattr(config_requests, "OUTCOME_WAIT_SECONDS", 0.01)
    before = server["config"].read_bytes()
    data = server["get"]("request-never").get_json()
    assert data["request"]["status"] == "cancelled"
    response = server["post"](ADD_THREE, "request-never")
    assert response.status_code == 409
    assert "stopped waiting" in response.get_json()["error"]
    assert server["config"].read_bytes() == before


def test_a_cancelled_post_stays_refused_however_many_ids_come_and_go(
    server, monkeypatch
):
    clock = FakeClock()
    registry = ConfigRequestRegistry(max_ids=3, ttl_seconds=60, clock=clock)
    _past_the_start(clock)
    monkeypatch.setattr(config_requests, "CONFIG_REQUESTS", registry)
    monkeypatch.setattr(config_requests, "OUTCOME_WAIT_SECONDS", 0)
    before = server["config"].read_bytes()
    received, release = _blocked_before_the_mutex(monkeypatch, registry)
    posting, posted = _run(server["post"], ADD_THREE, "request-late")
    assert received.wait(JOIN_TIMEOUT)
    # Only that first POST is held back.
    monkeypatch.delattr(registry, "receive")

    data = server["get"]("request-late").get_json()
    assert data["request"]["status"] == "cancelled"
    # Other saves fill the registry, and the TTL passes.
    for number in range(5):
        response = server["post"](
            {"action": "add", "kind": "streamers", "value": f"other{number}"},
            f"request-other-{number}",
        )
        assert response.status_code == 200
    clock.now += 600
    for number in range(5):
        server["get"](f"request-unseen-{number}")
    after_others = server["config"].read_bytes()
    assert after_others != before

    release.set()
    posting.join(JOIN_TIMEOUT)
    assert not posting.is_alive()
    assert posted["response"].status_code == 409
    assert "stopped waiting" in posted["response"].get_json()["error"]
    assert server["config"].read_bytes() == after_others
    assert "three" not in _usernames(server["get"]().get_json())


def test_an_id_never_seen_just_after_a_start_is_unknown(server, monkeypatch):
    monkeypatch.setattr(config_requests, "OUTCOME_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(config_requests, "RESTART_UNCERTAIN_SECONDS", 3600)
    data = server["get"]("request-before-restart").get_json()
    assert data["request"]["status"] == "unknown"
    # Still never applied here.
    assert server["post"](ADD_THREE, "request-before-restart").status_code == 409
