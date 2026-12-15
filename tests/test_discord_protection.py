"""Discord webhook protection: rate cap, repeat drop, 429 pause, 401/404 stop.

Every request goes to a fake session; the clock is a fake the tests move.
Discord is built with its two required arguments and the optional switches
are set afterwards, so these tests fail on their request counts (not on a
missing keyword) against a Discord without the rules.
"""

import inspect
import logging
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from TwitchChannelPointsMiner.classes import Discord as discord_module
from TwitchChannelPointsMiner.classes.Discord import Discord
from TwitchChannelPointsMiner.classes.Settings import Events

WEBHOOK_TOKEN = "s3cr3t-T0KEN-value"
WEBHOOK = f"https://discord.com/api/webhooks/123456789/{WEBHOOK_TOKEN}"
OTHER_WEBHOOK = "https://discord.com/api/webhooks/987654321/other-token-value"

CAPPED = "Discord notifications are capped at 30 per 10 minutes; this one was not sent."
PAUSED = (
    "Discord rate limited the notifications (HTTP 429); "
    "skipping them until the pause ends."
)
LATCHED = (
    "Discord rejected the webhook (HTTP 401 or 404); "
    "not posting until its URL changes."
)
# An event the repeat drop applies to (DROP_CLAIM is exempt from it).
REPEATING = Events.DROP_STATUS


class FakeResponse:
    def __init__(self, status=204, retry_after=None, body=None):
        self.status_code = status
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} for url", response=self)


class FakeDiscordServer:
    """Answers posts from a script of responses (then 204), counting them."""

    def __init__(self):
        self.lock = threading.Lock()
        self.posts = []
        self.script = []
        # Called (once each, in order) while a request is out, before it is
        # answered: another send that runs in the middle of this one.
        self.hooks = []

    def answer(self, *responses):
        self.script.extend(responses)

    def post(self, **kwargs):
        with self.lock:
            self.posts.append(kwargs)
            hook = self.hooks.pop(0) if self.hooks else None
        if hook is not None:
            hook()
        with self.lock:
            return self.script.pop(0) if self.script else FakeResponse()

    def session(self):
        return SimpleNamespace(post=self.post, close=lambda: None)

    @property
    def count(self):
        with self.lock:
            return len(self.posts)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def server():
    fake = FakeDiscordServer()
    with patch(
        "TwitchChannelPointsMiner.classes.Discord.requests.Session",
        side_effect=fake.session,
    ):
        yield fake


@pytest.fixture
def clock():
    fake = FakeClock()
    with patch("TwitchChannelPointsMiner.classes.Discord.monotonic", fake, create=True):
        yield fake


@pytest.fixture
def sleep():
    with patch("TwitchChannelPointsMiner.classes.NotificationError.time.sleep") as fake:
        yield fake


def make_discord(webhook=WEBHOOK, events=None, **switches):
    discord = Discord(
        webhook, events or [Events.DROP_CLAIM, Events.CONFIGURATION, REPEATING]
    )
    for name, value in switches.items():
        # A misspelt switch must fail here, not leave the rule off unseen.
        assert name in ("embeds", "rate_limit", "drop_repeats"), name
        try:
            setattr(discord, name, value)
        except AttributeError:
            # Master's Discord has no slot for the switches: its tests then
            # fail on their request counts and payloads.
            pass
    return discord


def send_test(discord, message="Test", event=Events.CONFIGURATION):
    return discord.send_test(message, event)


def multi_part_message(parts):
    # About 1900 characters per post, so the message takes ``parts`` posts.
    lines = [f"Line {index:04d} " + "x" * 80 for index in range(21 * parts - 1)]
    return "\n".join(lines)


# --- Rate cap (rate_limit=True) -------------------------------------------


def test_cap_allows_30_posts_per_10_minutes_then_drops(server, clock):
    discord = make_discord(rate_limit=True)

    for index in range(30):
        assert discord.send(f"Claim {index}", Events.DROP_CLAIM) == (True, None)
        clock.advance(1)
    result = discord.send("Claim 30", Events.DROP_CLAIM)

    assert server.count == 30
    assert result == (False, CAPPED)


def test_cap_resumes_once_the_window_slides(server, clock):
    discord = make_discord(rate_limit=True)
    for index in range(30):
        discord.send(f"Claim {index}", Events.DROP_CLAIM)
        clock.advance(10)
    assert discord.send("Over", Events.DROP_CLAIM) == (False, CAPPED)

    # The first request was 300 s ago; 300 s more and it leaves the window.
    clock.advance(300)
    assert discord.send("Again", Events.DROP_CLAIM) == (True, None)
    assert discord.send("And again", Events.DROP_CLAIM) == (False, CAPPED)
    assert server.count == 31


def test_cap_cuts_a_split_notification_with_its_part(server, clock):
    discord = make_discord(rate_limit=True)
    for index in range(28):
        discord.send(f"Claim {index}", Events.DROP_CLAIM)

    result = discord.send(multi_part_message(3), Events.DROP_CLAIM)

    assert server.count == 30
    assert result == (
        False,
        "Discord notifications are capped at 30 per 10 minutes; "
        "this one was not sent (part 3 of 3).",
    )


def test_cap_warns_once_while_capped(server, clock, caplog):
    discord = make_discord(rate_limit=True)
    for index in range(30):
        discord.send(f"Claim {index}", Events.DROP_CLAIM)

    with caplog.at_level(logging.DEBUG):
        for index in range(5):
            discord.send(f"Over {index}", Events.DROP_CLAIM)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "cap of 30" in warnings[0].getMessage()
    assert server.count == 30


def test_cap_off_by_default(server, clock):
    discord = make_discord()

    for index in range(40):
        assert discord.send(f"Claim {index}", Events.DROP_CLAIM) == (True, None)

    assert server.count == 40


def test_cap_counts_the_short_retry(server, clock, sleep):
    discord = make_discord(rate_limit=True)
    for index in range(29):
        discord.send(f"Claim {index}", Events.DROP_CLAIM)
    server.answer(FakeResponse(429, retry_after="2"))

    result = discord.send("Limited", Events.DROP_CLAIM)

    # The 30th request was the 429; its retry would be the 31st.
    assert server.count == 30
    assert result == (False, CAPPED)


def test_threads_sending_at_once_make_exactly_30_requests(server, clock):
    discord = make_discord(rate_limit=True)
    start = threading.Barrier(8)
    results = []

    def hammer(worker):
        start.wait(timeout=5)
        for index in range(10):
            results.append(discord.send(f"{worker}-{index}", Events.DROP_CLAIM))

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert server.count == 30
    assert results.count((True, None)) == 30
    assert results.count((False, CAPPED)) == 50


# --- Repeat drop (drop_repeats=True) -------------------------------------


def test_repeat_within_10_minutes_is_dropped_without_a_request(server, clock):
    discord = make_discord(drop_repeats=True)

    assert discord.send("Claim A", REPEATING) == (True, None)
    clock.advance(60)
    assert discord.send("  Claim A\n", REPEATING) is None

    assert server.count == 1


def test_repeat_of_other_event_or_text_still_posts(server, clock):
    discord = make_discord(drop_repeats=True)

    discord.send("Claim A", REPEATING)
    assert discord.send("Claim A", Events.CONFIGURATION) == (True, None)
    assert discord.send("Claim B", REPEATING) == (True, None)

    assert server.count == 3


def test_repeat_posts_again_after_10_minutes(server, clock):
    discord = make_discord(drop_repeats=True)

    discord.send("Claim A", REPEATING)
    clock.advance(600)
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 2


def test_repeat_window_runs_from_the_last_sent_post(server, clock):
    # A notification recurring every 5 minutes still goes out once per
    # window: a dropped repeat doesn't push the window on.
    discord = make_discord(drop_repeats=True)

    assert discord.send("Claim A", REPEATING) == (True, None)
    clock.advance(300)
    assert discord.send("Claim A", REPEATING) is None
    clock.advance(299)
    assert discord.send("Claim A", REPEATING) is None
    clock.advance(2)
    # 601 s after the sent post, though only 2 s after the last drop.
    assert discord.send("Claim A", REPEATING) == (True, None)
    clock.advance(300)
    # The window now runs from that second post.
    assert discord.send("Claim A", REPEATING) is None

    assert server.count == 2


def test_drop_claims_are_never_dropped_as_repeats(server, clock):
    # Each claim line is a claim Twitch accepted; the same reward claimed
    # twice reads the same, and both are news.
    discord = make_discord(drop_repeats=True)

    assert discord.send("Claim X", Events.DROP_CLAIM) == (True, None)
    clock.advance(60)
    assert discord.send("Claim X", Events.DROP_CLAIM) == (True, None)
    # Another event with the same text twice is still dropped.
    assert discord.send("Claim X", REPEATING) == (True, None)
    assert discord.send("Claim X", REPEATING) is None

    assert server.count == 3


def test_repeat_drop_off_by_default(server, clock):
    discord = make_discord()

    discord.send("Claim A", REPEATING)
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 2


def test_repeat_logs_only_the_event(server, clock, caplog):
    discord = make_discord(drop_repeats=True)
    discord.send("Secret text", REPEATING)

    with caplog.at_level(logging.DEBUG):
        discord.send("Secret text", REPEATING)

    messages = [r.getMessage() for r in caplog.records]
    assert any("DROP_STATUS" in m for m in messages)
    assert not any("Secret text" in m for m in messages)


def test_notification_dropped_by_the_pause_is_not_remembered(server, clock, sleep):
    discord = make_discord(drop_repeats=True)
    server.answer(FakeResponse(429))
    discord.send("First", REPEATING)

    assert discord.send("Claim A", REPEATING) == (False, PAUSED)
    clock.advance(60)
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 2


def test_notification_dropped_by_the_latch_is_not_remembered(server, clock):
    discord = make_discord(drop_repeats=True)
    server.answer(FakeResponse(404))
    discord.send("First", REPEATING)

    assert discord.send("Claim A", REPEATING) == (False, LATCHED)
    discord.webhook_api = OTHER_WEBHOOK
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 2


def test_notification_dropped_by_the_cap_is_not_remembered(server, clock):
    discord = make_discord(drop_repeats=True, rate_limit=True)
    # Spread out, so the first slot frees up well inside the repeat window
    # of the capped notification (a key wrongly kept would still drop it).
    for index in range(30):
        discord.send(f"Claim {index}", REPEATING)
        clock.advance(10)

    assert discord.send("Claim A", REPEATING) == (False, CAPPED)
    # The first request (300 s ago) leaves the 10-minute window in 301 s.
    clock.advance(301)
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 31


def test_repeat_sent_meanwhile_by_another_send_is_dropped(server, clock):
    # Two sends of the same notification both pass the first repeat check;
    # the one that reaches its request second must still be dropped.
    discord = make_discord(drop_repeats=True)
    session = server.session
    other = []

    def session_with_other_send():
        # Runs after this send's first check, before its request: the other
        # send of the same notification goes out in between.
        server_patch.side_effect = session
        other.append(discord.send("Claim A", REPEATING))
        return session()

    with patch(
        "TwitchChannelPointsMiner.classes.Discord.requests.Session",
        side_effect=session_with_other_send,
    ) as server_patch:
        result = discord.send("Claim A", REPEATING)

    assert other == [(True, None)]
    assert result is None
    assert server.count == 1


def test_repeat_keys_stay_bounded(server, clock):
    discord = make_discord(drop_repeats=True)

    for index in range(300):
        discord.send(f"Claim {index}", REPEATING)

    states = discord_module._STATES
    assert states
    assert all(len(state.recent) <= 256 for state in states.values())
    # The oldest were evicted, so they post again.
    assert discord.send("Claim 0", REPEATING) == (True, None)
    assert discord.send("Claim 299", REPEATING) is None


# --- HTTP 429 pause --------------------------------------------------------


@pytest.mark.parametrize(
    ("retry_after", "pause"),
    (("30", 60), (None, 60), ("120", 120), ("7200", 3600)),
)
def test_429_without_a_short_retry_pauses(server, clock, sleep, retry_after, pause):
    discord = make_discord()
    server.answer(FakeResponse(429, retry_after=retry_after))

    result = discord.send("Limited", Events.DROP_CLAIM)

    assert result == (False, "Discord rate limited the notification (HTTP 429).")
    clock.advance(pause - 1)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)
    assert server.count == 1
    clock.advance(1)
    assert discord.send("After", Events.DROP_CLAIM) == (True, None)
    assert server.count == 2
    sleep.assert_not_called()


def test_429_hint_from_the_json_body(server, clock, sleep):
    discord = make_discord()
    server.answer(FakeResponse(429, body={"retry_after": 300.5}))

    discord.send("Limited", Events.DROP_CLAIM)

    clock.advance(300)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)
    clock.advance(1)
    assert discord.send("After", Events.DROP_CLAIM) == (True, None)
    sleep.assert_not_called()


def test_429_again_after_the_short_retry_pauses(server, clock, sleep):
    discord = make_discord()
    server.answer(
        FakeResponse(429, retry_after="2"), FakeResponse(429, retry_after="2")
    )

    discord.send("Limited", Events.DROP_CLAIM)

    sleep.assert_called_once_with(2.0)
    assert server.count == 2
    clock.advance(59)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)
    assert server.count == 2


def test_short_429_retry_that_succeeds_does_not_pause(server, clock, sleep):
    discord = make_discord()
    server.answer(FakeResponse(429, retry_after="2"))

    assert discord.send("Limited", Events.DROP_CLAIM) == (True, None)
    assert discord.send("Next", Events.DROP_CLAIM) == (True, None)

    sleep.assert_called_once_with(2.0)
    assert server.count == 3


def test_429_stops_the_remaining_parts(server, clock, sleep):
    discord = make_discord()
    server.answer(FakeResponse(), FakeResponse(429, retry_after="30"))

    result = discord.send(multi_part_message(3), Events.DROP_CLAIM)

    assert server.count == 2
    assert result == (
        False,
        "Discord rate limited the notification (HTTP 429) (part 2 of 3).",
    )
    assert discord.send("Next", Events.DROP_CLAIM) == (False, PAUSED)


def test_a_later_shorter_pause_never_shortens_one(server, clock, sleep):
    discord = make_discord()
    # A's request answers 429 with a 60 s hint, but while it is out, B is
    # sent and paused for 3000 s first. A settling later keeps B's pause.
    server.hooks.append(lambda: discord.send("B", Events.DROP_CLAIM))
    server.answer(
        FakeResponse(429, retry_after="3000"), FakeResponse(429, retry_after="60")
    )

    discord.send("A", Events.DROP_CLAIM)

    assert server.count == 2
    clock.advance(2999)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)
    clock.advance(1)
    assert discord.send("After", Events.DROP_CLAIM) == (True, None)


def test_a_later_longer_pause_extends_one(server, clock, sleep):
    discord = make_discord()
    server.hooks.append(lambda: discord.send("B", Events.DROP_CLAIM))
    server.answer(
        FakeResponse(429, retry_after="60"), FakeResponse(429, retry_after="3000")
    )

    discord.send("A", Events.DROP_CLAIM)

    clock.advance(2999)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)


def test_429_pause_logs_one_warning(server, clock, sleep, caplog):
    discord = make_discord()
    server.answer(FakeResponse(429, retry_after="90"))

    with caplog.at_level(logging.DEBUG):
        discord.send("Limited", Events.DROP_CLAIM)
        discord.send("During", Events.DROP_CLAIM)

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == [
        "Discord rate limited notifications (HTTP 429); not posting for 90s."
    ]


# --- HTTP 401 / 404 stop ----------------------------------------------------


@pytest.mark.parametrize("status", (401, 404))
def test_401_or_404_stops_until_the_url_changes(server, clock, status, caplog):
    discord = make_discord()
    server.answer(FakeResponse(status))

    with caplog.at_level(logging.DEBUG):
        discord.send("Rejected", Events.DROP_CLAIM)
    clock.advance(86400)
    assert discord.send("Later", Events.DROP_CLAIM) == (False, LATCHED)
    assert discord.send("Later still", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 1

    discord.webhook_api = OTHER_WEBHOOK
    assert discord.send("New URL", Events.DROP_CLAIM) == (True, None)
    assert server.count == 2
    assert server.posts[-1]["url"] == OTHER_WEBHOOK
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == [
        f"Discord webhook answered HTTP {status}; "
        "notifications to it stop until its URL changes."
    ]


def test_url_changed_back_to_the_rejected_one_stays_stopped(server, clock):
    discord = make_discord()
    server.answer(FakeResponse(404))
    discord.send("Rejected", Events.DROP_CLAIM)

    discord.webhook_api = OTHER_WEBHOOK
    discord.send("New URL", Events.DROP_CLAIM)
    discord.webhook_api = WEBHOOK

    assert discord.send("Old URL", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 2


@pytest.mark.parametrize("status", (403, 500, 400))
def test_other_statuses_do_not_stop(server, clock, status):
    discord = make_discord()
    server.answer(FakeResponse(status))

    assert discord.send("Rejected", Events.DROP_CLAIM)[0] is False
    assert discord.send("Next", Events.DROP_CLAIM) == (True, None)
    assert server.count == 2


def test_latch_keeps_only_a_digest_of_the_url(server, clock):
    discord = make_discord()
    server.answer(FakeResponse(401))
    discord.send("Rejected", Events.DROP_CLAIM)

    states = discord_module._STATES
    state = repr(
        [
            (key, [getattr(record, slot) for slot in record.__slots__])
            for key, record in states.items()
        ]
    )
    assert states
    assert WEBHOOK_TOKEN not in state
    assert "123456789" not in state


# --- Dashboard test ---------------------------------------------------------


def test_dashboard_test_is_sent_past_the_stop_but_does_not_lift_it(server, clock):
    discord = make_discord()
    server.answer(FakeResponse(404))
    discord.send("Rejected", Events.DROP_CLAIM)

    # It goes out and says what Discord answers now...
    assert send_test(discord) == (True, None)
    # ...but the stop stays until the miner restarts.
    assert discord.send("After", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 2


def test_dashboard_test_waits_out_the_pause_without_a_request(server, clock, sleep):
    discord = make_discord()
    server.answer(FakeResponse(429, retry_after="600"))
    discord.send("Limited", Events.DROP_CLAIM)
    assert discord.send("During", Events.DROP_CLAIM) == (False, PAUSED)

    # No request: another 429 would only lengthen the pause.
    assert send_test(discord) == (False, PAUSED)
    assert server.count == 1
    clock.advance(600)
    assert send_test(discord) == (True, None)
    assert discord.send("Later", Events.DROP_CLAIM) == (True, None)
    assert server.count == 3


def test_dashboard_test_stopped_by_a_pause_set_meanwhile(server, clock, sleep):
    # The test passes the first check; the running miner's post is answered
    # 429 before the test's request: the test is stopped before it goes out.
    running = make_discord()
    session = server.session

    def session_with_a_429_meanwhile():
        server_patch.side_effect = session
        server.answer(FakeResponse(429, retry_after="600"))
        assert running.send("Limited", Events.DROP_CLAIM)[0] is False
        return session()

    with patch(
        "TwitchChannelPointsMiner.classes.Discord.requests.Session",
        side_effect=session_with_a_429_meanwhile,
    ) as server_patch:
        result = send_test(make_discord())

    assert result == (False, PAUSED)
    assert server.count == 1


def test_dashboard_test_bypasses_the_repeat_drop(server, clock):
    discord = make_discord(drop_repeats=True)
    discord.send("Test", Events.CONFIGURATION)

    assert send_test(discord, "Test") == (True, None)
    assert send_test(discord, "Test") == (True, None)
    assert server.count == 3


def test_dashboard_test_counts_toward_the_cap(server, clock):
    discord = make_discord(rate_limit=True)
    for index in range(30):
        discord.send(f"Claim {index}", Events.DROP_CLAIM)

    assert send_test(discord) == (False, CAPPED)
    assert server.count == 30


def test_dashboard_test_404_sets_the_latch(server, clock):
    discord = make_discord()
    server.answer(FakeResponse(404))

    assert send_test(discord)[0] is False
    assert discord.send("After", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 1


def test_dashboard_test_429_pauses_the_notifications(server, clock, sleep):
    # A 429 the test gets holds for every post.
    discord = make_discord()
    server.answer(FakeResponse(429, retry_after="600"))

    assert send_test(discord)[0] is False
    assert discord.send("After", Events.DROP_CLAIM) == (False, PAUSED)
    assert server.count == 1
    clock.advance(600)
    assert discord.send("Later", Events.DROP_CLAIM) == (True, None)
    assert server.count == 2


def test_a_stop_answered_after_a_delivered_test_holds(server, clock):
    # The miner's post is out when the dashboard's test goes out and is
    # delivered; the post's 404 then arrives. A stop is never lifted, so the
    # order the answers arrive in doesn't matter.
    running = make_discord()
    server.hooks.append(lambda: send_test(make_discord()))
    # Answers in the order they are given: the test's, then the post's.
    server.answer(FakeResponse(204), FakeResponse(404))

    assert running.send("Rejected", Events.DROP_CLAIM)[0] is False
    assert running.send("After", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 2


def test_pauses_answered_out_of_order_keep_the_latest_end(server, clock, sleep):
    # A post is out when another is answered 429 with a short wait; the
    # first one's longer 429 then arrives: the longer pause wins.
    running = make_discord()
    server.hooks.append(lambda: running.send("Second", Events.DROP_CLAIM))
    server.answer(
        FakeResponse(429, retry_after="60"), FakeResponse(429, retry_after="3000")
    )

    assert running.send("First", Events.DROP_CLAIM)[0] is False
    clock.advance(61)
    assert running.send("After", Events.DROP_CLAIM) == (False, PAUSED)
    clock.advance(3000)
    assert running.send("Later", Events.DROP_CLAIM) == (True, None)
    assert server.count == 3


# --- Secrets ----------------------------------------------------------------


def _leaks(text):
    return text is not None and (WEBHOOK in text or WEBHOOK_TOKEN in text)


def test_no_rule_path_logs_or_returns_the_webhook_url(server, clock, sleep, caplog):
    discord = make_discord(rate_limit=True, drop_repeats=True, embeds=True)
    results = []
    with caplog.at_level(logging.DEBUG, logger=""):
        # Repeat drop, then 429 short retry, 429 pause, pause skip.
        results.append(discord.send("A", REPEATING))
        results.append(discord.send("A", REPEATING))
        server.answer(FakeResponse(429, retry_after="2"), FakeResponse(429))
        results.append(discord.send("B", Events.DROP_CLAIM))
        results.append(discord.send("C", Events.DROP_CLAIM))
        clock.advance(60)
        # 401 latch, latch skip, and a test sent past it.
        server.answer(FakeResponse(401))
        results.append(discord.send("D", Events.DROP_CLAIM))
        results.append(discord.send("E", Events.DROP_CLAIM))
        results.append(send_test(discord))
        # The stop lasts: go on with another webhook carrying the same token.
        discord.webhook_api = f"https://discord.com/api/webhooks/555/{WEBHOOK_TOKEN}"
        # A request error whose message quotes the URL.
        server.answer(FakeResponse(500))
        results.append(discord.send("F", Events.DROP_CLAIM))
        with patch.object(
            FakeDiscordServer,
            "post",
            side_effect=requests.ConnectionError(f"Max retries for url: {WEBHOOK}"),
        ):
            results.append(discord.send("G", Events.DROP_CLAIM))
        # Cap.
        for index in range(40):
            results.append(discord.send(f"H{index}", Events.DROP_CLAIM))

    assert (False, CAPPED) in results
    for record in caplog.records:
        assert not _leaks(record.getMessage())
        assert not _leaks(str(record.msg))
        assert not _leaks(repr(record.args))
        assert not _leaks(record.exc_text)
        assert record.exc_info is None
    for result in results:
        assert result is None or not _leaks(result[1])


# --- Embeds -----------------------------------------------------------------


def _details(**overrides):
    from datetime import datetime, timezone

    details = {
        "reward": "Golden *Hat*",
        "image_url": "https://static-cdn.jtvnw.net/drops/hat.png",
        "game": "Some_Game",
        "campaign": "Winter [event](https://evil.example)",
        "ends_at": datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc),
    }
    details.update(overrides)
    return details


def _send_with_details(discord, message, details):
    # A Discord without the details parameter (master's) is sent the message
    # alone, so these tests fail on its payload; with the parameter, any
    # exception reaches the test.
    if "details" not in inspect.signature(discord.send).parameters:
        return discord.send(message, Events.DROP_CLAIM)
    return discord.send(message, Events.DROP_CLAIM, details=details)


def test_embed_payload_shape(server, clock):
    discord = make_discord(embeds=True)

    result = _send_with_details(discord, "Claim @everyone `x`\nline 2", _details())

    assert result == (True, None)
    assert server.count == 1
    post = server.posts[0]
    assert "data" not in post
    assert post["url"] == WEBHOOK
    assert post["params"] == {"wait": "true"}
    assert post["timeout"] == (5, 15)
    epoch = 1798740000
    assert post["json"] == {
        "username": "Twitch Channel Points Miner",
        "avatar_url": "https://i.imgur.com/X9fEkhT.png",
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": "Drop claimed: Golden \\*Hat\\*",
                "description": "Claim \\@everyone \\`x\\`\nline 2",
                "color": 0x9146FF,
                "thumbnail": {"url": "https://static-cdn.jtvnw.net/drops/hat.png"},
                "fields": [
                    {"name": "Game", "value": "Some\\_Game", "inline": True},
                    {
                        "name": "Campaign",
                        "value": "Winter \\[event\\]\\(https\\:\\/\\/evil\\.example\\)",
                        "inline": True,
                    },
                    {
                        "name": "Campaign ends",
                        "value": f"<t:{epoch}:f> (<t:{epoch}:R>)",
                    },
                ],
            }
        ],
    }


@pytest.mark.parametrize(
    "image_url",
    (
        "http://static-cdn.jtvnw.net/hat.png",
        "javascript:alert(1)",
        "/relative/hat.png",
        "https://example.com/a b.png",
        "https://example.com/(hat).png",
        "https://example.com/<hat>.png",
        "https://example.com/" + "a" * 500,
        12345,
    ),
)
def test_embed_drops_an_unsafe_image(server, clock, image_url):
    discord = make_discord(embeds=True)

    _send_with_details(discord, "Claim", _details(image_url=image_url))

    embed = server.posts[0]["json"]["embeds"][0]
    assert "thumbnail" not in embed


def test_embed_clamps_long_names(server, clock):
    discord = make_discord(embeds=True)

    _send_with_details(discord, "Claim", _details(reward="R" * 400, game="." * 2000))

    embed = server.posts[0]["json"]["embeds"][0]
    assert len(embed["title"]) == 256
    assert embed["title"].endswith("…")
    game = embed["fields"][0]["value"]
    assert len(game) <= 1024
    # An escape is never cut in half.
    assert game == "\\." * 511 + "…"


def test_embed_treats_a_naive_end_as_utc(server, clock):
    from datetime import datetime

    discord = make_discord(embeds=True)

    _send_with_details(
        discord, "Claim", _details(ends_at=datetime(2026, 12, 31, 18, 0))
    )

    fields = server.posts[0]["json"]["embeds"][0]["fields"]
    assert fields[-1]["value"] == "<t:1798740000:f> (<t:1798740000:R>)"


def test_oversize_description_falls_back_to_text(server, clock):
    discord = make_discord(embeds=True)
    message = "!" * 2100  # 4200 once escaped

    result = _send_with_details(discord, message, _details())

    assert result == (True, None)
    # Today's text post: the message split over two code-fenced posts.
    assert server.posts == [
        text_payload("`" + "!" * 1998 + "`"),
        text_payload("`" + "!" * 102 + "`"),
    ]


def test_embed_over_6000_falls_back_to_text(server, clock):
    discord = make_discord(embeds=True)
    message = "a" * 4000

    _send_with_details(discord, message, _details(game="g" * 1000, campaign="c" * 1000))

    assert "data" in server.posts[0]


def text_payload(content):
    return {
        "url": WEBHOOK,
        "params": {"wait": "true"},
        "data": {
            "content": content,
            "username": "Twitch Channel Points Miner",
            "avatar_url": "https://i.imgur.com/X9fEkhT.png",
        },
        "timeout": (5, 15),
    }


def test_embeds_on_without_details_posts_todays_text(server, clock):
    discord = make_discord(embeds=True)

    discord.send("Claim hat", Events.DROP_CLAIM)

    assert server.posts == [text_payload("`Claim hat`")]


def test_embeds_off_with_details_posts_todays_text(server, clock):
    discord = make_discord()

    _send_with_details(discord, "Claim hat", _details())

    assert server.posts == [text_payload("`Claim hat`")]


def test_details_with_only_a_campaign_post_text(server, clock):
    discord = make_discord(embeds=True)

    _send_with_details(discord, "Claim hat", {"campaign": "Winter"})

    assert server.posts == [text_payload("`Claim hat`")]


def test_urllib3_request_line_does_not_log_the_webhook_token(monkeypatch):
    """A real request through requests and urllib3 to a loopback server.

    urllib3 logs each request line, path included, at DEBUG. The miner's
    log filter (SensitiveUrlFilter, on the handler every record goes through)
    must take the webhook token out of it.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from TwitchChannelPointsMiner.logger import SensitiveUrlFilter

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    capture = Capture(logging.DEBUG)
    capture.addFilter(SensitiveUrlFilter())
    root = logging.getLogger()
    urllib3_logger = logging.getLogger("urllib3")
    previous_level = urllib3_logger.level
    root.addHandler(capture)
    urllib3_logger.setLevel(logging.DEBUG)
    try:
        port = httpd.server_address[1]
        webhook = f"http://127.0.0.1:{port}/api/webhooks/123456789/{WEBHOOK_TOKEN}"
        discord = Discord(webhook, [Events.DROP_CLAIM])
        assert discord.send("Claim A", Events.DROP_CLAIM) == (True, None)
    finally:
        root.removeHandler(capture)
        urllib3_logger.setLevel(previous_level)
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    request_lines = [
        record.getMessage()
        for record in records
        if record.name.startswith("urllib3") and "/api/webhooks/" in record.getMessage()
    ]
    # The request line was logged (so the check below means something).
    assert request_lines
    assert all("/api/webhooks/123456789/<redacted>" in line for line in request_lines)
    for record in records:
        assert WEBHOOK_TOKEN not in record.getMessage()


def test_a_redirect_is_not_followed(monkeypatch):
    """A real requests Session with an in-memory adapter that answers 308.

    A followed redirect would be a second POST that none of the rules saw
    (the cap counts one), so it must not be sent.
    """
    from requests.adapters import BaseAdapter

    class RedirectingAdapter(BaseAdapter):
        def __init__(self):
            super().__init__()
            self.sent = []

        def send(self, request, **kwargs):
            self.sent.append(request.url)
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.raw = None
            response._content = b""
            if len(self.sent) == 1:
                response.status_code = 308
                response.headers["Location"] = (
                    "https://discord.com/api/webhooks/123456789/other"
                )
            else:
                response.status_code = 204
            return response

        def close(self):
            pass

    adapter = RedirectingAdapter()
    real_session = requests.Session

    def session_with_adapter():
        session = real_session()
        session.mount("https://", adapter)
        return session

    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Discord.requests.Session",
        session_with_adapter,
    )
    discord = make_discord(rate_limit=True)

    success, reason = discord.send("Claim A", Events.DROP_CLAIM)

    assert len(adapter.sent) == 1
    assert success is False
    assert "redirect" in reason
    assert WEBHOOK_TOKEN not in reason


# --- State per webhook URL ---------------------------------------------------


def test_a_failed_notification_is_not_a_repeat(server, clock):
    discord = make_discord(drop_repeats=True)
    server.answer(FakeResponse(500))

    assert discord.send("Claim A", REPEATING)[0] is False
    clock.advance(60)
    # Nothing got through the first time: this one is news.
    assert discord.send("Claim A", REPEATING) == (True, None)
    assert discord.send("Claim A", REPEATING) is None

    assert server.count == 2


def test_a_notification_rate_limited_then_resent_after_the_pause_posts(
    server, clock, sleep
):
    discord = make_discord(drop_repeats=True)
    server.answer(FakeResponse(429, retry_after="30"))

    assert discord.send("Claim A", REPEATING)[0] is False
    clock.advance(61)
    assert discord.send("Claim A", REPEATING) == (True, None)

    assert server.count == 2


def test_a_part_that_got_through_keeps_the_repeat(server, clock):
    discord = make_discord(drop_repeats=True)
    message = multi_part_message(2)
    server.answer(FakeResponse(204), FakeResponse(500))

    assert discord.send(message, REPEATING)[0] is False
    # Its first part was posted: sending it all again is a repeat.
    assert discord.send(message, REPEATING) is None

    assert server.count == 2


def test_the_dashboards_own_notifier_shares_the_webhooks_stop(server, clock):
    # The dashboard's Send test builds a new Discord from config.py: it sees
    # the running miner's stop, and a 404 it gets stops the running miner.
    running = make_discord()
    server.answer(FakeResponse(404))
    running.send("Rejected", Events.DROP_CLAIM)

    assert make_discord().send("Other", Events.DROP_CLAIM) == (False, LATCHED)

    other_running = make_discord(webhook=OTHER_WEBHOOK)
    server.answer(FakeResponse(404))
    assert send_test(make_discord(webhook=OTHER_WEBHOOK))[0] is False
    assert other_running.send("After", Events.DROP_CLAIM) == (False, LATCHED)
    assert server.count == 2


def test_the_dashboards_own_notifier_shares_the_webhooks_cap_and_pause(
    server, clock, sleep
):
    running = make_discord(rate_limit=True)
    for index in range(30):
        running.send(f"Claim {index}", Events.DROP_CLAIM)
    assert send_test(make_discord(rate_limit=True)) == (False, CAPPED)
    assert server.count == 30

    clock.advance(600)
    server.answer(FakeResponse(429, retry_after="120"))
    assert send_test(make_discord(rate_limit=True))[0] is False
    assert running.send("After", Events.DROP_CLAIM) == (False, PAUSED)
    assert server.count == 31


def test_the_rule_state_is_not_part_of_the_settings_snapshot():
    # The config watcher compares _freeze() snapshots of the settings to
    # spot edits that need a restart; identical Discord settings must match.
    from TwitchChannelPointsMiner.runner import _freeze

    first = make_discord(rate_limit=True, drop_repeats=True)
    second = make_discord(rate_limit=True, drop_repeats=True)

    assert _freeze(first) == _freeze(second)
    assert _freeze(first) != _freeze(make_discord(rate_limit=True))


def test_a_redirect_without_a_location_is_not_delivered(monkeypatch):
    # requests doesn't follow it and raise_for_status() lets it through, but
    # Discord didn't take the post.
    from requests.adapters import BaseAdapter

    class FoundAdapter(BaseAdapter):
        def __init__(self):
            super().__init__()
            self.sent = 0

        def send(self, request, **kwargs):
            self.sent += 1
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.raw = None
            response._content = b""
            response.status_code = 302 if self.sent == 1 else 204
            return response

        def close(self):
            pass

    adapter = FoundAdapter()
    real_session = requests.Session

    def session_with_adapter():
        session = real_session()
        session.mount("https://", adapter)
        return session

    monkeypatch.setattr(
        "TwitchChannelPointsMiner.classes.Discord.requests.Session",
        session_with_adapter,
    )
    discord = make_discord(drop_repeats=True)

    success, reason = discord.send("Claim A", REPEATING)

    assert success is False
    assert "302" in reason
    assert WEBHOOK_TOKEN not in reason
    # Not delivered, so sending it again is not a repeat.
    assert discord.send("Claim A", REPEATING) == (True, None)
    assert adapter.sent == 2
