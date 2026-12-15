"""Reward details for notifications, and how the handler passes them on."""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from TwitchChannelPointsMiner.classes.Discord import Discord
from TwitchChannelPointsMiner.classes.NotificationDetails import drop_claim_details
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.logger import NotificationHandler

END = datetime(2026, 12, 31, 18, 0)


def fake_drop(**overrides):
    values = {
        "name": "Hat drop",
        "benefit": "Golden Hat, Cape",
        "item_art_url": "https://static-cdn.jtvnw.net/hat.png",
        "end_at": END,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def fake_campaign(**overrides):
    values = {
        "name": "Winter Event",
        "game": {"displayName": "Some Game", "name": "some game"},
        "end_at": END + timedelta(days=1),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_builds_details_from_drop_and_campaign():
    assert drop_claim_details(fake_drop(), fake_campaign()) == {
        "reward": "Golden Hat, Cape",
        "image_url": "https://static-cdn.jtvnw.net/hat.png",
        "game": "Some Game",
        "campaign": "Winter Event",
        # The campaign's end, not the drop's; naive means UTC.
        "ends_at": datetime(2027, 1, 1, 18, 0, tzinfo=timezone.utc),
    }


def test_overrides_and_fallbacks():
    details = drop_claim_details(
        fake_drop(benefit="", item_art_url=None),
        fake_campaign(game={"name": "fallback game"}, end_at=None),
        campaign_name="Quest name",
        game_name="Category name",
    )

    # No campaign end: the drop's own end (an earlier window, perhaps) is
    # not shown in its place.
    assert details == {
        "reward": "Hat drop",
        "game": "Category name",
        "campaign": "Quest name",
    }
    no_override = drop_claim_details(
        fake_drop(), fake_campaign(game={"name": "fallback game"})
    )
    assert no_override["game"] == "fallback game"


def test_aware_end_is_converted_to_utc():
    aware = datetime(2026, 12, 31, 20, 0, tzinfo=timezone(timedelta(hours=2)))

    details = drop_claim_details(fake_drop(), fake_campaign(end_at=aware))

    assert details["ends_at"] == datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
    assert details["ends_at"].tzinfo is timezone.utc


def test_a_claim_without_its_campaign_shows_no_end():
    # The inventory and quest claim passes pass names only, no campaign.
    details = drop_claim_details(
        fake_drop(), campaign_name="Quest name", game_name="Category name"
    )

    assert "ends_at" not in details
    assert details["campaign"] == "Quest name"


def test_never_raises_on_junk():
    class Exploding:
        def __getattr__(self, name):
            raise RuntimeError(name)

    assert drop_claim_details(None) == {}
    assert drop_claim_details(Exploding(), Exploding()) == {}
    assert (
        drop_claim_details(
            SimpleNamespace(benefit=5, item_art_url=["x"], end_at="2026-12-31"),
            SimpleNamespace(name=None, game="Some Game", end_at=1),
            campaign_name=3,
            game_name=object(),
        )
        == {}
    )


def test_keeps_what_it_read_before_a_failure():
    class LateFailure:
        benefit = "Golden Hat"
        item_art_url = "https://static-cdn.jtvnw.net/hat.png"

        @property
        def end_at(self):
            raise RuntimeError("broken")

    details = drop_claim_details(LateFailure(), fake_campaign(end_at=None))

    assert details["reward"] == "Golden Hat"
    assert details["campaign"] == "Winter Event"
    assert "ends_at" not in details


# --- Handler plumbing -------------------------------------------------------


class TwoArgumentNotifier:
    """A notifier with today's two-argument send()."""

    def __init__(self):
        self.events = [str(Events.DROP_CLAIM)]
        self.calls = []

    def send(self, message, event):
        self.calls.append((message, event))
        return (True, None)


def _record(**extra):
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "Claim", (), None)
    record.event = Events.DROP_CLAIM
    for name, value in extra.items():
        setattr(record, name, value)
    return record


def test_handler_passes_details_only_to_discord():
    discord = Discord("https://discord.example/hook", [Events.DROP_CLAIM])
    other = TwoArgumentNotifier()
    details = drop_claim_details(fake_drop(), fake_campaign())
    record = _record(notification_details=details)

    with patch.object(Discord, "send", autospec=True) as discord_send:
        NotificationHandler._send(discord, record, "Claim")
    NotificationHandler._send(other, record, "Claim")

    discord_send.assert_called_once_with(
        discord, "Claim", Events.DROP_CLAIM, details=details
    )
    assert other.calls == [("Claim", Events.DROP_CLAIM)]


def test_handler_passes_no_details_without_them():
    discord = Discord("https://discord.example/hook", [Events.DROP_CLAIM])

    with patch.object(Discord, "send", autospec=True) as discord_send:
        NotificationHandler._send(discord, _record(), "Claim")
        NotificationHandler._send(discord, _record(notification_details={}), "Claim")
        NotificationHandler._send(
            discord, _record(notification_details="junk"), "Claim"
        )

    assert discord_send.call_count == 3
    for call in discord_send.call_args_list:
        assert call.kwargs == {}
        assert call.args == (discord, "Claim", Events.DROP_CLAIM)


def test_handler_needs_the_class_to_ask_for_details():
    # An instance attribute is not enough: only a class that declares it.
    other = TwoArgumentNotifier()
    other.accepts_details = True

    NotificationHandler._send(
        other, _record(notification_details={"reward": "Hat"}), "Claim"
    )

    assert other.calls == [("Claim", Events.DROP_CLAIM)]


def test_handler_ignores_a_none_result():
    handler = NotificationHandler.__new__(NotificationHandler)
    handler._failures = {}

    handler._report_result("discord", None)

    assert handler._failures == {}
