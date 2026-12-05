"""The Config tab's Configure dialog: reading and writing every streamer
setting, the bet settings included (config_editor.update_streamer)."""

import ast
import codecs
import json
from types import SimpleNamespace

import pytest

import TwitchChannelPointsMiner.config_editor as config_editor
from TwitchChannelPointsMiner.classes.Chat import (
    DEFAULT_GIFT_SUB_MESSAGE,
    MAX_CHAT_MESSAGE_LENGTH,
    ChatPresence,
)
from TwitchChannelPointsMiner.classes.entities.Bet import (
    BetSettings,
    Condition,
    DelayMode,
    FilterCondition,
    OutcomeKeys,
    Strategy,
)
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings
from TwitchChannelPointsMiner.classes.Twitch import Twitch
from TwitchChannelPointsMiner.config_editor import (
    ConfigEditError,
    read_managed_web_config,
    update_managed_web_config,
)
from TwitchChannelPointsMiner.runner import _load_config
from TwitchChannelPointsMiner.utils import set_default_settings

HEADER = """\
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer, StreamerSettings
"""
BET_IMPORT = (
    "from TwitchChannelPointsMiner.classes.entities.Bet import "
    "BetSettings, Condition, DelayMode, FilterCondition, OutcomeKeys, Strategy\n"
)


def write(path, streamers, defaults="StreamerSettings()", header=HEADER):
    path.write_text(
        header + f"""
MINER_CONFIG = {{
    "username": "example",
    "streamer_settings": {defaults},
}}
STREAMERS = {streamers}
MINE_CONFIG = {{"categories": []}}
ANALYTICS_CONFIG = None
""",
        encoding="utf-8",
    )


def update(path, username, settings):
    return update_managed_web_config(
        path,
        {"action": "update_streamer", "username": username, "settings": settings},
    )


def settings_of(path, username):
    result = read_managed_web_config(path)
    return next(
        item["settings"] for item in result["streamers"] if item["username"] == username
    )


def streamer_of(path, username):
    result = read_managed_web_config(path)
    return next(item for item in result["streamers"] if item["username"] == username)


def loaded_settings(path, username):
    streamer = next(
        item
        for item in _load_config(path).STREAMERS
        if getattr(item, "username", item) == username
    )
    return getattr(streamer, "settings", None)


def streamers_source(path):
    source = path.read_text(encoding="utf-8")
    return source[source.index("STREAMERS = ") : source.index("MINE_CONFIG")]


def test_defaults_match_the_miners_own():
    streamer = StreamerSettings()
    streamer.default()
    for name, default in config_editor.STREAMER_SETTING_DEFAULTS.items():
        if name == "bet":
            continue
        value = getattr(streamer, name)
        assert (value.name if name == "chat" else value) == default, name
    assert set(config_editor.STREAMER_SETTING_DEFAULTS) == set(
        StreamerSettings.__slots__
    )
    bet = BetSettings()
    bet.default()
    for name, default in config_editor.BET_SETTING_DEFAULTS.items():
        value = getattr(bet, name)
        if name in config_editor.BET_ENUM_FIELDS:
            value = value.name
        assert value == default, name
    assert set(config_editor.BET_SETTING_DEFAULTS) == set(BetSettings.__slots__)
    assert config_editor.DEFAULT_GIFT_SUB_MESSAGE == DEFAULT_GIFT_SUB_MESSAGE
    assert config_editor.MAX_GIFT_SUB_MESSAGE_LENGTH == MAX_CHAT_MESSAGE_LENGTH


def test_choice_lists_match_the_miners_enums():
    assert set(config_editor.BET_STRATEGIES) == set(Strategy.__members__)
    assert set(config_editor.BET_DELAY_MODES) == set(DelayMode.__members__)
    assert set(config_editor.FILTER_CONDITIONS) == set(Condition.__members__)
    assert set(config_editor.CHAT_PRESENCES) == set(ChatPresence.__members__)
    outcome_keys = {
        name
        for name, value in vars(OutcomeKeys).items()
        if not name.startswith("_") and isinstance(value, str)
    }
    assert set(config_editor.FILTER_OUTCOME_KEYS) == outcome_keys
    for name in config_editor.FILTER_OUTCOME_KEYS:
        assert getattr(OutcomeKeys, name) == name.lower()


def test_every_setting_is_read_with_bet_fields_inherited_one_by_one(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    "plain",
    Streamer(
        "custom",
        settings=StreamerSettings(
            watch_streak=False,
            community_goals=True,
            gift_sub_thanks=True,
            gift_sub_message="Thanks {gifter}!",
            bet=BetSettings(
                strategy=Strategy.NUMBER_2,
                percentage=None,
                delay_mode=DelayMode.PERCENTAGE,
                delay=0.25,
                filter_condition=FilterCondition(OutcomeKeys.ODDS, Condition.GTE, 1.3),
            ),
        ),
    ),
    Streamer("string_key", settings=StreamerSettings(bet=BetSettings(
        filter_condition=FilterCondition(by="total_points", where=Condition.LT, value=5)
    ))),
]""",
        defaults="StreamerSettings(chat=ChatPresence.NEVER, bet=BetSettings("
        "percentage=7, stealth_mode=True, max_points=1000))",
        header=HEADER + BET_IMPORT,
    )

    result = read_managed_web_config(config)
    plain = settings_of(config, "plain")
    custom = settings_of(config, "custom")

    assert plain["chat"] == "NEVER"
    assert plain["watch_streak"] is True
    assert plain["gift_sub_message"] == "Thanks for the sub!"
    assert plain["bet"] == {
        **config_editor.BET_SETTING_DEFAULTS,
        "percentage": 7,
        "stealth_mode": True,
        "max_points": 1000,
    }
    assert result["streamer_defaults"]["bet"] == plain["bet"]
    assert custom["watch_streak"] is False
    assert custom["community_goals"] is True
    assert custom["gift_sub_thanks"] is True
    assert custom["gift_sub_message"] == "Thanks {gifter}!"
    # percentage=None inherits the global 7, as copy_values_if_none does.
    assert custom["bet"] == {
        **plain["bet"],
        "strategy": "NUMBER_2",
        "delay_mode": "PERCENTAGE",
        "delay": 0.25,
        "filter_condition": {"by": "ODDS", "where": "GTE", "value": 1.3},
    }
    assert settings_of(config, "string_key")["bet"]["filter_condition"] == {
        "by": "TOTAL_POINTS",
        "where": "LT",
        "value": 5,
    }


def test_a_bet_change_gives_a_plain_entry_bet_settings_with_only_that(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '["one", "two"]',
        defaults="StreamerSettings(bet=BetSettings(percentage=7))",
        header=HEADER
        + "from TwitchChannelPointsMiner.classes.entities.Bet import BetSettings\n",
    )

    update(
        config,
        "one",
        {
            "watch_streak": False,
            "gift_sub_thanks": True,
            "gift_sub_message": "Thanks {gifter} for the {tier} sub!",
            "bet": {
                # Equal to the inherited value, but chosen for this
                # streamer: written, so it no longer follows the global one.
                "percentage": 7,
                "strategy": "MOST_VOTED",
                "delay_mode": "FROM_START",
                "delay": 2.5,
                "filter_condition": {"by": "TOTAL_USERS", "where": "GT", "value": 200},
            },
        },
    )

    source = config.read_text(encoding="utf-8")
    assert streamers_source(config) == (
        'STREAMERS = [Streamer("one", settings=StreamerSettings(watch_streak=False, '
        "gift_sub_thanks=True, gift_sub_message='Thanks {gifter} for the {tier} sub!', "
        "bet=BetSettings(strategy=Strategy.MOST_VOTED, percentage=7, "
        "delay_mode=DelayMode.FROM_START, delay=2.5, filter_condition=FilterCondition(by=OutcomeKeys.TOTAL_USERS, "
        'where=Condition.GT, value=200)))), "two"]\n'
    )
    # Only the names not imported yet are imported.
    assert (
        "from TwitchChannelPointsMiner.classes.entities.Bet import Condition, "
        "DelayMode, FilterCondition, OutcomeKeys, Strategy\n"
    ) in source
    settings = loaded_settings(config, "one")
    assert settings.watch_streak is False
    assert settings.bet.strategy is Strategy.MOST_VOTED
    assert settings.bet.percentage == 7
    assert settings.bet.delay_mode is DelayMode.FROM_START
    assert settings.bet.filter_condition.by == OutcomeKeys.TOTAL_USERS
    assert settings.bet.filter_condition.where is Condition.GT
    assert settings_of(config, "one")["bet"]["percentage"] == 7
    # The bet fields not submitted stay inherited.
    inherited = streamer_of(config, "one")["inherited"]
    assert "bet.percentage" not in inherited
    assert {"bet.max_points", "bet.stealth_mode"} <= set(inherited)


def test_an_inherited_bet_field_set_to_the_global_value_is_written(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "strategy=Strategy.HIGH_ODDS)))]",
        defaults="StreamerSettings(bet=BetSettings(percentage=7))",
        header=HEADER + BET_IMPORT,
    )
    assert "bet.percentage" in streamer_of(config, "one")["inherited"]
    # A save of another setting leaves the bet fields inherited.
    update(config, "one", {"favorite": True, "bet": {"strategy": "SMART"}})
    assert (
        'Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "strategy=Strategy.SMART), favorite=True))"
    ) in streamers_source(config)
    assert "bet.percentage" in streamer_of(config, "one")["inherited"]

    update(config, "one", {"bet": {"percentage": 7}})

    assert (
        'Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "strategy=Strategy.SMART, percentage=7), favorite=True))"
    ) in streamers_source(config)
    assert "bet.percentage" not in streamer_of(config, "one")["inherited"]
    # A later change of the global percentage no longer changes this one.
    source = config.read_text(encoding="utf-8")
    config.write_text(
        source.replace(
            "StreamerSettings(bet=BetSettings(percentage=7))",
            "StreamerSettings(bet=BetSettings(percentage=9))",
        ),
        encoding="utf-8",
    )
    assert runtime_bet(config, "one").percentage == 7
    assert settings_of(config, "one")["bet"]["percentage"] == 7

    # The streamer's own value now: submitting it again changes nothing.
    before = config.read_bytes()
    update(config, "one", {"bet": {"percentage": 7}})
    assert config.read_bytes() == before

    # None hands it back to the global percentage.
    update(config, "one", {"bet": {"percentage": None}})
    assert (
        'Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "strategy=Strategy.SMART), favorite=True))"
    ) in streamers_source(config)
    assert "bet.percentage" in streamer_of(config, "one")["inherited"]
    assert runtime_bet(config, "one").percentage == 9


@pytest.mark.parametrize(
    "newline, bom",
    [("\n", b""), ("\r\n", b""), ("\r\n", codecs.BOM_UTF8)],
    ids=["lf", "crlf", "bom-crlf"],
)
def test_bet_fields_are_changed_in_place_keeping_comments(tmp_path, newline, bom):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            make_predictions=True,  # bets on
            bet=BetSettings(
                strategy=Strategy.SMART,  # the usual
                max_points=234,
                filter_condition=FilterCondition(
                    by=OutcomeKeys.TOTAL_USERS, where=Condition.LTE,
                    value=-(
                        # how many
                        800
                    ),
                ),  # few users
            ),
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )
    # write() may already have written CRLF (on Windows): start from LF.
    text = config.read_bytes().replace(b"\r\n", b"\n")
    config.write_bytes(bom + text.replace(b"\n", newline.encode()))

    update(
        config,
        "one",
        {
            "bet": {
                "strategy": "HIGH_ODDS",
                "stealth_mode": True,
                "filter_condition": {"by": "ODDS", "where": "GTE", "value": 1.5},
            }
        },
    )

    assert streamers_source(config) == """STREAMERS = [
    Streamer(
        "one",
        settings=StreamerSettings(
            make_predictions=True,  # bets on
            bet=BetSettings(
                strategy=Strategy.HIGH_ODDS,  # the usual
                max_points=234,
                filter_condition=FilterCondition(
                    by=OutcomeKeys.ODDS, where=Condition.GTE,
                    # how many
                    value=1.5,
                ),  # few users
                stealth_mode=True,
            ),
        ),
    ),
]
"""
    # Everything was imported already.
    assert config.read_text(encoding="utf-8").count("import") == 3
    # The file keeps its BOM and its line breaks, on the moved comment and
    # the inserted setting too.
    raw = config.read_bytes()
    assert raw.startswith(bom)
    body = raw[len(bom) :]
    assert not body.startswith(codecs.BOM_UTF8)
    if newline == "\r\n":
        assert b"\r\r" not in body
        assert body.count(b"\n") == body.count(b"\r\n")
        assert b"\r" not in body.replace(b"\r\n", b"")
    else:
        assert b"\r" not in body
    for line in (
        "                strategy=Strategy.HIGH_ODDS,  # the usual",
        "                    # how many",
        "                    value=1.5,",
        "                ),  # few users",
        "                stealth_mode=True,",
    ):
        assert (line + newline).encode("utf-8") in body
    bet = settings_of(config, "one")["bet"]
    assert bet["strategy"] == "HIGH_ODDS"
    assert bet["max_points"] == 234
    assert bet["stealth_mode"] is True
    assert bet["filter_condition"] == {"by": "ODDS", "where": "GTE", "value": 1.5}
    # Last: loading the config drops a BOM from the file.
    settings = loaded_settings(config, "one")
    assert settings.bet.max_points == 234
    assert settings.bet.stealth_mode is True


def test_a_bet_of_none_is_replaced_and_a_filter_can_be_turned_off(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=None)), '
        'Streamer("two", settings=StreamerSettings(bet=BetSettings('
        "filter_condition=FilterCondition(by=OutcomeKeys.ODDS, "
        "where=Condition.GT, value=2))))]",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"minimum_points": 20000}})
    update(config, "two", {"bet": {"filter_condition": None}})

    assert "StreamerSettings(bet=BetSettings(minimum_points=20000))" in (
        streamers_source(config)
    )
    assert loaded_settings(config, "two").bet.filter_condition is None
    assert settings_of(config, "two")["bet"]["filter_condition"] is None


def test_a_filter_the_global_settings_set_cant_be_turned_off(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults="StreamerSettings(bet=BetSettings(filter_condition=FilterCondition("
        "by=OutcomeKeys.ODDS, where=Condition.GT, value=2)))",
        header=HEADER + BET_IMPORT,
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match="can't be turned off"):
        update(config, "one", {"bet": {"filter_condition": None}})
    assert config.read_text(encoding="utf-8") == before

    # A filter of its own is fine.
    update(
        config,
        "one",
        {"bet": {"filter_condition": {"by": "ODDS", "where": "GT", "value": 3}}},
    )
    assert loaded_settings(config, "one").bet.filter_condition.value == 3


def test_a_filter_cant_be_turned_off_while_the_global_one_is_unreadable(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults="StreamerSettings(bet=BetSettings(filter_condition=FILTER))",
        header=HEADER
        + BET_IMPORT
        + "FILTER = FilterCondition(by=OutcomeKeys.ODDS, where=Condition.GT, value=2)\n",
    )

    with pytest.raises(ConfigEditError, match="can't be turned off"):
        update(config, "one", {"bet": {"filter_condition": None}})


def test_an_unreadable_inherited_bet_field_is_written_even_when_it_looks_unchanged(
    tmp_path,
):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults="StreamerSettings(bet=BetSettings(percentage=PERCENT))",
        header=HEADER + BET_IMPORT + "PERCENT = 9\n",
    )

    # The dashboard marks the percentage it can't read as unknown.
    assert streamer_of(config, "one")["unknown"] == ["bet.percentage"]
    assert streamer_of(config, "one")["locked"] == []
    update(config, "one", {"bet": {"percentage": 5}})

    assert loaded_settings(config, "one").bet.percentage == 5


@pytest.mark.parametrize(
    "streamer, message",
    [
        ('Streamer("one", settings=StreamerSettings(bet=BET))', "BetSettings"),
        (
            'Streamer("one", settings=StreamerSettings(bet=BetSettings(**OPTIONS)))',
            "BetSettings",
        ),
        (
            'Streamer("one", settings=StreamerSettings(bet=BetSettings('
            "strategy=STRATEGY)))",
            "strategy for one",
        ),
        (
            'Streamer("one", settings=StreamerSettings(bet=BetSettings('
            "strategy=Strategy.SMART if True else None)))",
            "strategy for one",
        ),
    ],
    ids=["variable", "unpacked", "variable-field", "expression"],
)
def test_bet_settings_the_dashboard_cant_read_are_refused(tmp_path, streamer, message):
    config = tmp_path / "config.py"
    write(
        config,
        f"[{streamer}]",
        header=HEADER
        + BET_IMPORT
        + "BET = BetSettings()\nOPTIONS = {}\nSTRATEGY = Strategy.SMART\n",
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match=message):
        update(config, "one", {"bet": {"strategy": "HIGH_ODDS"}})
    assert config.read_text(encoding="utf-8") == before


def test_an_unreadable_bet_field_left_alone_doesnt_block_other_fields(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "percentage=PERCENT)))]",
        header=HEADER + BET_IMPORT + "PERCENT = 9\n",
    )

    update(config, "one", {"bet": {"stealth_mode": True}})

    settings = loaded_settings(config, "one")
    assert settings.bet.percentage == 9
    assert settings.bet.stealth_mode is True


@pytest.mark.parametrize(
    "settings",
    [
        {"watch_streak": "yes"},
        {"community_goals": 1},
        {"gift_sub_thanks": None},
        {"gift_sub_message": ""},
        {"gift_sub_message": "   "},
        {"gift_sub_message": "a\nPRIVMSG #x :b"},
        {"gift_sub_message": "a b"},
        {"gift_sub_message": "x" * 501},
        {"gift_sub_message": 5},
        {"bet": "SMART"},
        {"bet": {"unknown": 1}},
        {"bet": {"strategy": "NUMBER_9"}},
        {"bet": {"delay_mode": "SOMETIME"}},
        {"bet": {"percentage": 101}},
        {"bet": {"percentage": 2.5}},
        {"bet": {"percentage": True}},
        {"bet": {"percentage_gap": -1}},
        {"bet": {"max_points": -1}},
        {"bet": {"minimum_points": "5"}},
        {"bet": {"stealth_mode": 1}},
        {"bet": {"delay": -1}},
        {"bet": {"delay": float("inf")}},
        {"bet": {"delay": False}},
        {"bet": {"delay_mode": "PERCENTAGE"}},
        {"bet": {"delay_mode": "PERCENTAGE", "delay": 1.5}},
        {"bet": {"filter_condition": {"by": "ODDS", "where": "GT"}}},
        {"bet": {"filter_condition": {"by": "odds", "where": "GT", "value": 1}}},
        {"bet": {"filter_condition": {"by": "ODDS", "where": "NE", "value": 1}}},
        {"bet": {"filter_condition": {"by": "ODDS", "where": "GT", "value": "1"}}},
        {"bet": {"filter_condition": "ODDS > 1"}},
        # Unhashable values are refused, not a TypeError from a set lookup.
        {"chat": ["ALWAYS"]},
        {"chat": {"ALWAYS": 1}},
        {"bet": {"strategy": ["SMART"]}},
        {"bet": {"delay_mode": {"FROM_START": 1}}},
        {"bet": {"filter_condition": {"by": ["ODDS"], "where": "GT", "value": 1}}},
        {"bet": {"filter_condition": {"by": "ODDS", "where": {"GT": 1}, "value": 1}}},
    ],
)
def test_invalid_settings_are_refused(tmp_path, settings):
    config = tmp_path / "config.py"
    write(config, '["one"]')
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError):
        update(config, "one", settings)
    assert config.read_text(encoding="utf-8") == before


def test_a_delay_of_a_share_fits_the_percentage_delay_mode(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]')

    update(config, "one", {"bet": {"delay_mode": "PERCENTAGE", "delay": 0.2}})

    settings = loaded_settings(config, "one")
    assert settings.bet.delay_mode is DelayMode.PERCENTAGE
    assert settings.bet.delay == 0.2


def test_a_streak_window_of_one_minute_is_not_true(tmp_path):
    config = tmp_path / "config.py"
    write(config, '[Streamer("one", settings=StreamerSettings(streak_only=True))]')

    update(config, "one", {"streak_only": 1})

    settings = loaded_settings(config, "one")
    # The miner takes a custom window only from an int (1.0 would be
    # the default window).
    assert type(settings.streak_only) is int
    assert settings.streak_only == 1
    assert Twitch._streak_only_watch_window(SimpleNamespace(settings=settings)) == 1


def test_a_bet_import_is_refused_when_config_binds_the_name_itself(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]', header=HEADER + "Strategy = None\n")
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match="may bind Strategy"):
        update(config, "one", {"bet": {"strategy": "HIGH_ODDS"}})
    assert config.read_text(encoding="utf-8") == before


def test_written_settings_parse_as_the_values_sent(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]')

    update(
        config,
        "one",
        {
            "gift_sub_message": 'It\'s "quoted" {gifter} \\ done',
            "bet": {"delay": 1e-05, "max_points": 10**12},
        },
    )

    tree = ast.parse(config.read_text(encoding="utf-8"))
    assert tree is not None
    settings = loaded_settings(config, "one")
    assert settings.gift_sub_message == 'It\'s "quoted" {gifter} \\ done'
    assert settings.bet.delay == 1e-05
    assert settings.bet.max_points == 10**12


def test_settings_the_dashboard_cant_read_are_reported_unknown_or_locked(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    "plain",
    Streamer(
        "custom",
        settings=StreamerSettings(
            points_limit=LIMIT, bet=BetSettings(percentage=3)
        ),
    ),
    Streamer("variable", SETTINGS),
    Streamer("whole_bet", settings=StreamerSettings(favorite=True, bet=BET)),
]""",
        defaults="StreamerSettings(chat=CHAT, bet=BetSettings(percentage=PERCENT))",
        header=HEADER
        + BET_IMPORT
        + "PERCENT = 9\nLIMIT = 5\nCHAT = ChatPresence.NEVER\n"
        + "SETTINGS = StreamerSettings()\nBET = BetSettings()\n",
    )

    result = read_managed_web_config(config)
    bet_keys = sorted(f"bet.{field}" for field in config_editor.BET_SETTING_NAMES)
    every_key = sorted(
        [name for name in config_editor.STREAMER_SETTING_NAMES if name != "bet"]
        + bet_keys
    )

    assert result["streamer_defaults_unknown"] == ["bet.percentage", "chat"]
    assert streamer_of(config, "plain")["unknown"] == ["bet.percentage", "chat"]
    assert streamer_of(config, "plain")["locked"] == []
    # Its own percentage is read; its own limit isn't, and can't be changed.
    assert streamer_of(config, "custom")["unknown"] == ["chat", "points_limit"]
    assert streamer_of(config, "custom")["locked"] == ["points_limit"]
    assert streamer_of(config, "variable")["unknown"] == every_key
    assert streamer_of(config, "variable")["locked"] == every_key
    assert streamer_of(config, "whole_bet")["unknown"] == bet_keys + ["chat"]
    assert streamer_of(config, "whole_bet")["locked"] == bet_keys


def test_positional_bet_settings_are_read_and_changed_in_place(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(Strategy.HIGH_ODDS, 10, filter_condition=None)
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )

    bet = settings_of(config, "one")["bet"]
    assert bet["strategy"] == "HIGH_ODDS"
    assert bet["percentage"] == 10
    assert streamer_of(config, "one")["unknown"] == []

    update(config, "one", {"bet": {"percentage": 12, "stealth_mode": True}})

    assert (
        "bet=BetSettings(Strategy.HIGH_ODDS, 12, filter_condition=None, "
        "stealth_mode=True)"
    ) in streamers_source(config)
    settings = loaded_settings(config, "one")
    assert settings.bet.strategy is Strategy.HIGH_ODDS
    assert settings.bet.percentage == 12
    assert settings.bet.stealth_mode is True


@pytest.mark.parametrize(
    "bet",
    [
        "BetSettings(Strategy.SMART, 1, 2, 3, 4, False, None, 6, DelayMode.FROM_END, 9)",
        "BetSettings(Strategy.SMART, strategy=Strategy.SMART)",
    ],
    ids=["too-many", "repeated"],
)
def test_bet_settings_python_would_refuse_are_unknown(tmp_path, bet):
    config = tmp_path / "config.py"
    write(
        config,
        f'[Streamer("one", settings=StreamerSettings(bet={bet}))]',
        header=HEADER + BET_IMPORT,
    )

    assert "bet.strategy" in streamer_of(config, "one")["locked"]
    with pytest.raises(ConfigEditError, match="BetSettings"):
        update(config, "one", {"bet": {"percentage": 8}})


def test_a_negative_filter_value_round_trips(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]')
    condition = {"by": "ODDS_PERCENTAGE", "where": "GT", "value": -1}

    update(config, "one", {"bet": {"filter_condition": condition}})
    assert settings_of(config, "one")["bet"]["filter_condition"] == condition
    assert streamer_of(config, "one")["unknown"] == []

    update(config, "one", {"bet": {"filter_condition": {**condition, "value": -2.5}}})
    assert "value=-2.5)" in streamers_source(config)
    assert settings_of(config, "one")["bet"]["filter_condition"]["value"] == -2.5
    assert loaded_settings(config, "one").bet.filter_condition.value == -2.5

    update(config, "one", {"bet": {"filter_condition": None}})
    assert settings_of(config, "one")["bet"]["filter_condition"] is None
    assert loaded_settings(config, "one").bet.filter_condition is None


def test_a_filter_change_keeps_the_rest_of_the_filter_as_written(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                filter_condition=FilterCondition(
                    "total_users",  # who bets
                    Condition.LTE,  # at most
                    800,  # people
                    decision="ignored",
                ),
            ),
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )

    update(
        config,
        "one",
        {
            "bet": {
                "filter_condition": {"by": "TOTAL_USERS", "where": "LTE", "value": 900}
            }
        },
    )

    assert """                filter_condition=FilterCondition(
                    "total_users",  # who bets
                    Condition.LTE,  # at most
                    900,  # people
                    decision="ignored",
                ),""" in streamers_source(config)

    update(
        config,
        "one",
        {"bet": {"filter_condition": {"by": "ODDS", "where": "GT", "value": 900}}},
    )

    assert """                filter_condition=FilterCondition(
                    OutcomeKeys.ODDS,  # who bets
                    Condition.GT,  # at most
                    900,  # people
                    decision="ignored",
                ),""" in streamers_source(config)
    condition = loaded_settings(config, "one").bet.filter_condition
    assert condition.by == OutcomeKeys.ODDS
    assert condition.where is Condition.GT


@pytest.mark.parametrize(
    "defaults, header",
    [
        ("StreamerSettings(points_limit=1000)", ""),
        ("StreamerSettings(points_limit=LIMIT)", "LIMIT = 1000\n"),
    ],
    ids=["global", "unreadable-global"],
)
def test_a_points_limit_cant_be_removed_while_the_global_one_is_set(
    tmp_path, defaults, header
):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(points_limit=50))]',
        defaults=defaults,
        header=HEADER + header,
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match="points limit can't be removed"):
        update(config, "one", {"points_limit": None})
    assert config.read_text(encoding="utf-8") == before
    update(config, "one", {"points_limit": 2000})
    assert loaded_settings(config, "one").points_limit == 2000


def test_a_points_limit_is_removed_when_no_global_one_is_set(tmp_path):
    config = tmp_path / "config.py"
    write(config, '[Streamer("one", settings=StreamerSettings(points_limit=50))]')

    update(config, "one", {"points_limit": None})

    assert settings_of(config, "one")["points_limit"] is None
    assert loaded_settings(config, "one").points_limit is None


@pytest.mark.parametrize(
    "bet, refused, accepted",
    [
        (
            "BetSettings(delay_mode=MODE)",
            {"delay": 3},
            {"delay": 0.5, "delay_mode": "PERCENTAGE"},
        ),
        (
            "BetSettings(delay=DELAY)",
            {"delay_mode": "PERCENTAGE"},
            {"delay_mode": "PERCENTAGE", "delay": 0.5},
        ),
    ],
    ids=["mode-unknown", "delay-unknown"],
)
def test_a_delay_needs_its_mode_when_the_other_cant_be_read(
    tmp_path, bet, refused, accepted
):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults=f"StreamerSettings(bet={bet})",
        header=HEADER + BET_IMPORT + "MODE = DelayMode.PERCENTAGE\nDELAY = 6\n",
    )

    with pytest.raises(ConfigEditError, match="choose it too"):
        update(config, "one", {"bet": refused})
    update(config, "one", {"bet": accepted})
    settings = loaded_settings(config, "one")
    assert settings.bet.delay == 0.5
    assert settings.bet.delay_mode is DelayMode.PERCENTAGE


@pytest.mark.parametrize(
    "later",
    [
        "STREAMERS[0].settings.bet.percentage = 25\n",
        "for streamer in STREAMERS:\n    streamer.settings.favorite = True\n",
        "ALIAS = STREAMERS\n",
        "STREAMERS += []\n",
        'globals()["STREAMERS"][0].settings.favorite = True\n',
        'exec("STREAMERS[0].settings.favorite = True")\n',
        "from somewhere import *\n",
    ],
    ids=["item", "loop", "alias", "augmented", "globals", "exec", "star-import"],
)
def test_settings_are_unknown_and_locked_when_streamers_changes_later(tmp_path, later):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=5)))]',
        header=HEADER + BET_IMPORT,
    )
    config.write_text(config.read_text(encoding="utf-8") + later, encoding="utf-8")
    before = config.read_text(encoding="utf-8")

    streamer = streamer_of(config, "one")
    assert "bet.percentage" in streamer["unknown"]
    assert "bet.percentage" in streamer["locked"]
    assert "favorite" in streamer["locked"]
    with pytest.raises(ConfigEditError, match="uses STREAMERS after setting it"):
        update(config, "one", {"bet": {"percentage": 10}})
    assert config.read_text(encoding="utf-8") == before


def test_other_names_and_an_earlier_star_import_leave_streamers_readable(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=5)))]',
        header="from TwitchChannelPointsMiner.classes.entities.Streamer import *\n"
        + HEADER
        + BET_IMPORT
        + "from TwitchChannelPointsMiner.classes.Settings import StreamerSource\n",
    )
    config.write_text(
        config.read_text(encoding="utf-8")
        + "SOURCE = StreamerSource.STREAMERS\n"
        + 'globals()["MINER_CONFIG"]["username"] = "example"\n',
        encoding="utf-8",
    )

    assert streamer_of(config, "one")["locked"] == []
    update(config, "one", {"bet": {"percentage": 10}})
    assert loaded_settings(config, "one").bet.percentage == 10


def test_turning_a_filter_off_keeps_the_comments_inside_it(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                filter_condition=FilterCondition(
                    by=OutcomeKeys.TOTAL_USERS,  # who bets
                    where=Condition.LTE,  # at most
                    value=800,  # people
                ),  # few users
            ),
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"filter_condition": None}})

    assert """            bet=BetSettings(
                # who bets
                # at most
                # people
                filter_condition=None,  # few users
            ),""" in streamers_source(config)
    assert loaded_settings(config, "one").bet.filter_condition is None


def test_a_change_that_would_lose_comments_inside_a_value_is_refused(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer("one", settings=StreamerSettings(bet=BetSettings(filter_condition=FilterCondition(
        by=OutcomeKeys.TOTAL_USERS,  # who bets
        where=Condition.LTE,
        value=800,
    )))),
]""",
        header=HEADER + BET_IMPORT,
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match="comments inside it"):
        update(config, "one", {"bet": {"filter_condition": None}})
    assert config.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "message",
    [
        "Thanks {",
        "Thanks }",
        "{gifter[name]}",
        "{gifter.upper}",
        "{0}",
        "{}",
        "{gifter:d}",
        "{gifter!x}",
        "{gifter:{tier}}",
    ],
)
def test_a_gift_sub_message_the_miner_cant_fill_is_refused(tmp_path, message):
    config = tmp_path / "config.py"
    write(config, '["one"]')

    with pytest.raises(ConfigEditError, match="can't fill"):
        update(config, "one", {"gift_sub_message": message})


@pytest.mark.parametrize(
    "message",
    [
        "Thanks {gifter}!",
        "{{literal}} {channel} {tier}",
        "Hi {unknown}",
        "{gifter:>12}",
        "{gifter!r}",
    ],
)
def test_a_gift_sub_message_the_miner_fills_is_saved(tmp_path, message):
    from TwitchChannelPointsMiner.classes.Chat import format_gift_sub_message

    config = tmp_path / "config.py"
    write(config, '["one"]')

    update(config, "one", {"gift_sub_message": message})

    assert loaded_settings(config, "one").gift_sub_message == message
    assert format_gift_sub_message(message, "Gifter", "chan", "Tier 1") != (
        format_gift_sub_message("{", "Gifter", "chan", "Tier 1")
    )


def test_a_filter_argument_change_keeps_the_comments_inside_it(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                filter_condition=FilterCondition(
                    by=OutcomeKeys.ODDS_PERCENTAGE,
                    where=Condition.GT,
                    value=-(
                        # explanation
                        1
                    ),
                ),
            ),
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )
    condition = {"by": "ODDS_PERCENTAGE", "where": "GT", "value": -2}

    update(config, "one", {"bet": {"filter_condition": condition}})

    assert """                filter_condition=FilterCondition(
                    by=OutcomeKeys.ODDS_PERCENTAGE,
                    where=Condition.GT,
                    # explanation
                    value=-2,
                ),""" in streamers_source(config)
    assert loaded_settings(config, "one").bet.filter_condition.value == -2


def test_a_positional_filter_argument_change_that_would_lose_comments_is_refused(
    tmp_path,
):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                filter_condition=FilterCondition(
                    OutcomeKeys.ODDS,
                    Condition.GT,
                    -(
                        # explanation
                        1
                    ),
                ),
            ),
        ),
    ),
]""",
        header=HEADER + BET_IMPORT,
    )
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError, match="comments inside it"):
        update(
            config,
            "one",
            {"bet": {"filter_condition": {"by": "ODDS", "where": "GT", "value": 2}}},
        )
    assert config.read_text(encoding="utf-8") == before


def test_numbers_json_cant_hold_are_unknown_and_the_reply_is_valid_json(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer("one", settings=StreamerSettings(points_limit=1e999, bet=BetSettings(
        percentage=1e999, delay=-1e999
    ))),
    "two",
]""",
        defaults="StreamerSettings(bet=BetSettings(filter_condition=FilterCondition("
        "by=OutcomeKeys.ODDS, where=Condition.GT, value=1e999)))",
        header=HEADER + BET_IMPORT,
    )

    result = read_managed_web_config(config)

    json.dumps(result, allow_nan=False)
    assert result["streamer_defaults_unknown"] == ["bet.filter_condition"]
    one = streamer_of(config, "one")
    assert {"points_limit", "bet.percentage", "bet.delay"} <= set(one["unknown"])
    # A literal can be replaced without losing anything.
    assert one["locked"] == []
    update(config, "one", {"points_limit": 300, "bet": {"percentage": 7}})
    assert loaded_settings(config, "one").points_limit == 300
    assert loaded_settings(config, "one").bet.percentage == 7


@pytest.mark.parametrize(
    "value",
    ['"1000"', "-5", "True", "2.5"],
)
def test_a_points_limit_the_dialog_cant_show_as_written_is_unknown(tmp_path, value):
    config = tmp_path / "config.py"
    write(
        config,
        f'[Streamer("one", settings=StreamerSettings(points_limit={value})), "two"]',
        defaults=f"StreamerSettings(points_limit={value})",
    )

    result = read_managed_web_config(config)

    assert result["streamer_defaults_unknown"] == ["points_limit"]
    assert result["streamer_defaults"]["points_limit"] is None
    one = streamer_of(config, "one")
    assert one["unknown"] == ["points_limit"]
    assert one["locked"] == []
    assert streamer_of(config, "two")["unknown"] == ["points_limit"]
    # Emptying it would inherit a global limit the dashboard can't read.
    with pytest.raises(ConfigEditError, match="points limit can't be removed"):
        update(config, "two", {"points_limit": None})
    update(config, "one", {"points_limit": 500})
    assert loaded_settings(config, "one").points_limit == 500
    assert "points_limit=500))" in streamers_source(config)


def test_a_value_equal_to_the_stand_in_of_an_unknown_one_is_still_written(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(points_limit=2.5))]',
        defaults="StreamerSettings(points_limit=1000)",
    )
    # Shown unknown, with the inherited 1000 standing in for it.
    assert streamer_of(config, "one")["unknown"] == ["points_limit"]
    assert settings_of(config, "one")["points_limit"] == 1000

    update(config, "one", {"points_limit": 1000})

    assert "points_limit=1000))" in streamers_source(config)
    assert loaded_settings(config, "one").points_limit == 1000


def test_integers_javascript_would_round_are_unknown_and_refused(tmp_path):
    big = 2**53 + 1
    config = tmp_path / "config.py"
    write(
        config,
        f"""[Streamer("one", settings=StreamerSettings(
    points_limit={big},
    bet=BetSettings(filter_condition=FilterCondition(
        by=OutcomeKeys.TOTAL_POINTS, where=Condition.LT, value={big}
    )),
))]""",
        header=HEADER + BET_IMPORT,
    )

    one = streamer_of(config, "one")
    assert {"points_limit", "bet.filter_condition"} <= set(one["unknown"])
    assert "bet.filter_condition" in one["locked"]
    assert "points_limit" not in one["locked"]
    for settings in (
        {"points_limit": big},
        {"bet": {"max_points": big}},
        {"bet": {"filter_condition": {"by": "ODDS", "where": "GT", "value": -big}}},
    ):
        with pytest.raises(ConfigEditError, match="can be at most"):
            update(config, "one", settings)
    update(config, "one", {"points_limit": 2**53 - 1})
    assert loaded_settings(config, "one").points_limit == 2**53 - 1


def test_a_gift_sub_message_a_text_box_cant_show_is_unknown_and_kept(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(gift_sub_message="Thanks\\n{gifter}!"))]',
    )

    one = streamer_of(config, "one")
    assert one["unknown"] == ["gift_sub_message"]
    assert one["locked"] == []
    update(config, "one", {"favorite": True})
    settings = loaded_settings(config, "one")
    assert settings.gift_sub_message == "Thanks\n{gifter}!"
    assert settings.favorite is True
    update(config, "one", {"gift_sub_message": "Thanks {gifter}!"})
    assert loaded_settings(config, "one").gift_sub_message == "Thanks {gifter}!"


WRAPPER = """
_RealBetSettings = BetSettings


def BetSettings(percentage=None, **rest):
    return _RealBetSettings(percentage=percentage * 2, **rest)

"""


def test_settings_of_a_wrapped_constructor_are_unknown_and_locked(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=5)))]',
        header=HEADER + BET_IMPORT + WRAPPER,
    )
    before = config.read_text(encoding="utf-8")

    one = streamer_of(config, "one")
    assert "bet.percentage" in one["unknown"]
    assert "bet.percentage" in one["locked"]
    with pytest.raises(ConfigEditError, match="may bind BetSettings itself"):
        update(config, "one", {"bet": {"percentage": 10}})
    assert config.read_text(encoding="utf-8") == before


def test_global_settings_of_a_wrapped_constructor_are_unknown(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults="StreamerSettings(bet=BetSettings(percentage=5))",
        header=HEADER + BET_IMPORT + WRAPPER,
    )

    result = read_managed_web_config(config)

    assert "bet.percentage" in result["streamer_defaults_unknown"]
    assert "bet.percentage" in streamer_of(config, "one")["unknown"]


def test_integer_literals_too_long_for_a_float_are_unknown(tmp_path):
    huge = "9" * 401
    config = tmp_path / "config.py"
    write(
        config,
        f"""[Streamer("one", settings=StreamerSettings(points_limit={huge}, bet=BetSettings(
    max_points={huge},
    filter_condition=FilterCondition(
        by=OutcomeKeys.TOTAL_POINTS, where=Condition.LT, value=-{huge}
    ),
)))]""",
        header=HEADER + BET_IMPORT,
    )

    result = read_managed_web_config(config)

    json.dumps(result, allow_nan=False)
    one = streamer_of(config, "one")
    assert {"points_limit", "bet.max_points", "bet.filter_condition"} <= set(
        one["unknown"]
    )
    with pytest.raises(ConfigEditError, match="can be at most"):
        update(config, "one", {"bet": {"delay": int(huge)}})


def test_bet_literals_the_dialog_cant_show_are_unknown_but_replaceable(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        'strategy="SMART", max_points=9007199254740992, stealth_mode=1, '
        "delay=-(5))))]",
        header=HEADER + BET_IMPORT,
    )

    one = streamer_of(config, "one")
    assert {"bet.strategy", "bet.max_points", "bet.stealth_mode"} <= set(one["unknown"])
    assert one["locked"] == []
    # The values shown in their place are written too when chosen.
    assert settings_of(config, "one")["bet"]["strategy"] == "SMART"
    update(
        config,
        "one",
        {"bet": {"strategy": "SMART", "max_points": 1000, "stealth_mode": False}},
    )

    assert (
        "bet=BetSettings(strategy=Strategy.SMART, max_points=1000, "
        "stealth_mode=False, delay=-(5))"
    ) in streamers_source(config)
    settings = loaded_settings(config, "one")
    assert settings.bet.strategy is Strategy.SMART
    assert settings.bet.max_points == 1000


@pytest.mark.parametrize(
    "message", ["{gifter:1000000}", "{gifter:>501}", "{gifter:.1000}", "{tier:x^9999}"]
)
def test_a_gift_sub_message_with_a_width_past_a_message_is_refused(tmp_path, message):
    config = tmp_path / "config.py"
    write(config, '["one"]')

    with pytest.raises(ConfigEditError, match="can't fill"):
        update(config, "one", {"gift_sub_message": message})


def test_a_gift_sub_message_counts_characters_as_python_does(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]')

    update(config, "one", {"gift_sub_message": "😀" * 500})
    assert loaded_settings(config, "one").gift_sub_message == "😀" * 500
    with pytest.raises(ConfigEditError, match="at most 500"):
        update(config, "one", {"gift_sub_message": "😀" * 501})


def test_a_filter_change_keeps_parts_config_py_changed_since(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "filter_condition=FilterCondition(by=OutcomeKeys.TOTAL_USERS, "
        "where=Condition.GT, value=100))))]",
        header=HEADER + BET_IMPORT,
    )
    # The dialog opened with TOTAL_USERS; config.py changes it meanwhile.
    config.write_text(
        config.read_text(encoding="utf-8").replace("TOTAL_USERS", "TOTAL_POINTS"),
        encoding="utf-8",
    )

    update(config, "one", {"bet": {"filter_condition": {"value": 5}}})

    assert settings_of(config, "one")["bet"]["filter_condition"] == {
        "by": "TOTAL_POINTS",
        "where": "GT",
        "value": 5,
    }


def test_a_filter_change_to_an_inherited_filter_writes_it_whole(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '["one"]',
        defaults="StreamerSettings(bet=BetSettings(filter_condition=FilterCondition("
        "by=OutcomeKeys.ODDS, where=Condition.GTE, value=1.5)))",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"filter_condition": {"where": "LT"}}})

    condition = loaded_settings(config, "one").bet.filter_condition
    assert condition.by == OutcomeKeys.ODDS
    assert condition.where is Condition.LT
    assert condition.value == 1.5


@pytest.mark.parametrize(
    "streamer, header",
    [
        ('"one"', ""),
        (
            'Streamer("one", settings=StreamerSettings(bet=BetSettings('
            "filter_condition=FILTER)))",
            "FILTER = None\n",
        ),
    ],
    ids=["off", "unreadable"],
)
def test_a_filter_change_is_refused_when_the_filter_is_off_or_unknown(
    tmp_path, streamer, header
):
    config = tmp_path / "config.py"
    write(config, f"[{streamer}]", header=HEADER + BET_IMPORT + header)
    before = config.read_text(encoding="utf-8")

    with pytest.raises(ConfigEditError):
        update(config, "one", {"bet": {"filter_condition": {"value": 5}}})
    assert config.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "condition",
    [{}, {"value": "5"}, {"by": "odds"}, {"value": 1, "extra": 2}],
)
def test_invalid_filter_parts_are_refused(tmp_path, condition):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "filter_condition=FilterCondition(by=OutcomeKeys.TOTAL_USERS, "
        "where=Condition.GT, value=100))))]",
        header=HEADER + BET_IMPORT,
    )

    with pytest.raises(ConfigEditError):
        update(config, "one", {"bet": {"filter_condition": condition}})


def runtime_bet(path, username):
    """The streamer's bet as the miner runs it: its own fields, the rest from
    streamer_settings (TwitchChannelPointsMiner.run)."""
    loaded = _load_config(path)
    defaults = loaded.MINER_CONFIG["streamer_settings"]
    defaults.default()
    defaults.bet.default()
    settings = loaded_settings(path, username) or StreamerSettings()
    return set_default_settings(settings.bet, defaults.bet)


@pytest.mark.parametrize(
    "newline, bom",
    [("\n", b""), ("\r\n", b""), ("\r\n", codecs.BOM_UTF8)],
    ids=["lf", "crlf", "bom-crlf"],
)
def test_a_bet_field_set_to_none_is_removed_and_inherits_again(tmp_path, newline, bom):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                # the usual
                strategy=Strategy.HIGH_ODDS,  # for now
                percentage=7,
                stealth_mode=True,
            ),
        ),
    ),
]""",
        defaults="StreamerSettings(bet=BetSettings(strategy=Strategy.PERCENTAGE))",
        header=HEADER + BET_IMPORT,
    )
    text = config.read_bytes().replace(b"\r\n", b"\n")
    config.write_bytes(bom + text.replace(b"\n", newline.encode()))
    assert streamer_of(config, "one")["inherited"] == [
        "bet.delay",
        "bet.delay_mode",
        "bet.max_points",
        "bet.minimum_points",
        "bet.percentage_gap",
    ]

    update(config, "one", {"bet": {"strategy": None, "stealth_mode": None}})

    # The comments of the removed keyword stay, on their own lines.
    assert streamers_source(config).replace("\r\n", "\n") == """STREAMERS = [
    Streamer(
        "one",
        settings=StreamerSettings(
            bet=BetSettings(
                # the usual
                # for now
                percentage=7,
            ),
        ),
    ),
]
"""
    raw = config.read_bytes()
    assert raw.startswith(bom)
    assert not raw[len(bom) :].startswith(codecs.BOM_UTF8)
    if newline == "\r\n":
        assert raw.count(b"\n") == raw.count(b"\r\n")
    else:
        assert b"\r" not in raw
    streamer = streamer_of(config, "one")
    assert "bet.strategy" in streamer["inherited"]
    assert "bet.stealth_mode" in streamer["inherited"]
    assert "bet.percentage" not in streamer["inherited"]
    # The dialog shows the inherited values.
    assert streamer["settings"]["bet"]["strategy"] == "PERCENTAGE"
    assert streamer["settings"]["bet"]["stealth_mode"] is False
    bet = runtime_bet(config, "one")
    assert bet.strategy is Strategy.PERCENTAGE
    assert bet.percentage == 7
    assert bet.stealth_mode is False


def test_removing_every_bet_field_keeps_an_empty_bet_settings(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(favorite=True, '
        "bet=BetSettings(percentage=7)))]",
        defaults="StreamerSettings(bet=BetSettings(percentage=3))",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"percentage": None}})

    assert (
        'Streamer("one", settings=StreamerSettings(favorite=True, '
        "bet=BetSettings()))"
    ) in streamers_source(config)
    assert streamer_of(config, "one")["inherited"] == sorted(
        f"bet.{field}" for field in config_editor.BET_INHERITABLE_FIELDS
    )
    assert runtime_bet(config, "one").percentage == 3


@pytest.mark.parametrize(
    "streamer",
    [
        '"one"',
        'Streamer("one")',
        'Streamer("one", settings=StreamerSettings(favorite=True))',
        'Streamer("one", settings=StreamerSettings(bet=None))',
        'Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=7)))',
        'Streamer("one", settings=StreamerSettings(bet=BetSettings(strategy=None)))',
    ],
)
def test_handing_back_a_bet_field_the_entry_doesnt_set_changes_nothing(
    tmp_path, streamer
):
    config = tmp_path / "config.py"
    write(config, f"[{streamer}]", header=HEADER + BET_IMPORT)
    before = config.read_bytes()

    update(config, "one", {"bet": {"strategy": None, "delay": None}})

    assert config.read_bytes() == before


def test_a_positional_bet_field_handed_back_becomes_none(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings('
        "bet=BetSettings(Strategy.HIGH_ODDS, 10, max_points=5)))]",
        defaults="StreamerSettings(bet=BetSettings(strategy=Strategy.MOST_VOTED))",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"strategy": None, "max_points": None}})

    # The percentage after it stays where it is.
    assert "bet=BetSettings(None, 10)))" in streamers_source(config)
    streamer = streamer_of(config, "one")
    assert "bet.strategy" in streamer["inherited"]
    assert "bet.percentage" not in streamer["inherited"]
    bet = runtime_bet(config, "one")
    assert bet.strategy is Strategy.MOST_VOTED
    assert bet.percentage == 10
    assert bet.max_points == 50000


def test_a_bet_field_sharing_its_line_keeps_the_comment_after_it(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=7,
        strategy=Strategy.SMART, delay=3  # the bet
    ))),
]""",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"delay": None}})

    assert "strategy=Strategy.SMART  # the bet\n" in streamers_source(config)


def test_a_bet_field_whose_comments_would_be_lost_is_refused(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        """[
    Streamer("one", settings=StreamerSettings(bet=BetSettings(percentage=7, delay=(  # the delay
        3
    ), strategy=Strategy.SMART))),
]""",
        header=HEADER + BET_IMPORT,
    )
    before = config.read_bytes()

    with pytest.raises(ConfigEditError, match="comments"):
        update(config, "one", {"bet": {"delay": None}})
    assert config.read_bytes() == before


def test_a_bet_field_handed_back_and_another_changed_in_one_save(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings('
        "bet=BetSettings(strategy=Strategy.SMART, percentage=4)))]",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": {"percentage": None, "strategy": "HIGH_ODDS"}})

    assert "bet=BetSettings(strategy=Strategy.HIGH_ODDS)" in streamers_source(config)


@pytest.mark.parametrize(
    "bet",
    [
        {"strategy": None, "percentage": None, "percentage_gap": None},
        {"max_points": None, "minimum_points": None, "stealth_mode": None},
        {"delay": None, "delay_mode": None},
    ],
)
def test_none_is_taken_for_the_bet_fields_streamer_settings_can_give(tmp_path, bet):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "strategy=Strategy.SMART, percentage=1, percentage_gap=2, max_points=3, "
        "minimum_points=4, stealth_mode=True, delay=5, "
        "delay_mode=DelayMode.FROM_START)))]",
        header=HEADER + BET_IMPORT,
    )

    update(config, "one", {"bet": bet})

    inherited = streamer_of(config, "one")["inherited"]
    assert {f"bet.{field}" for field in bet} <= set(inherited)
    assert len(inherited) == len(bet)


@pytest.mark.parametrize(
    "settings",
    [
        {"favorite": None},
        {"chat": None},
        {"gift_sub_message": None},
        {"streak_only": None},
        {"bet": None},
        {"bet": {"strategy": "None"}},
        {"bet": {"percentage": ""}},
        {"bet": {"stealth_mode": "inherit"}},
        {"bet": {"unknown_field": None}},
    ],
)
def test_none_is_refused_for_other_settings(tmp_path, settings):
    config = tmp_path / "config.py"
    write(config, '["one"]', header=HEADER + BET_IMPORT)
    before = config.read_bytes()

    with pytest.raises(ConfigEditError):
        update(config, "one", settings)
    assert config.read_bytes() == before


def test_a_web_config_migration_still_refuses_a_bet_field_of_none(tmp_path):
    config = tmp_path / "config.py"
    write(config, '["one"]', header=HEADER + BET_IMPORT)
    (tmp_path / "web-config.json").write_text(
        json.dumps(
            {"streamers": [{"username": "one", "settings": {"bet": {"delay": None}}}]}
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigEditError, match="delay"):
        config_editor.migrate_web_config(config)


@pytest.mark.parametrize(
    "streamer_bet, defaults_bet, submitted, message",
    [
        # The global delay doesn't fit this streamer's PERCENTAGE mode.
        (
            "delay_mode=DelayMode.PERCENTAGE, delay=0.5",
            "delay=4",
            {"delay": None},
            "share of the prediction window",
        ),
        # The global PERCENTAGE mode doesn't fit this streamer's delay.
        (
            "delay_mode=DelayMode.FROM_END, delay=5",
            "delay_mode=DelayMode.PERCENTAGE",
            {"delay_mode": None},
            "share of the prediction window",
        ),
        # The global delay can't be read to check it against PERCENTAGE.
        (
            "delay_mode=DelayMode.PERCENTAGE, delay=0.5",
            "delay=DELAY",
            {"delay": None},
            "global bet delay in streamer_settings",
        ),
        # The global mode can't be read to check this streamer's delay.
        (
            "delay_mode=DelayMode.FROM_END, delay=5",
            "delay_mode=MODE",
            {"delay_mode": None},
            "global bet delay mode in streamer_settings",
        ),
        # The global delay fits the mode chosen with it.
        (
            "delay_mode=DelayMode.FROM_START, delay=5",
            "delay=0.7",
            {"delay": None, "delay_mode": "PERCENTAGE"},
            None,
        ),
    ],
    ids=["delay", "mode", "unknown-delay", "unknown-mode", "fits"],
)
def test_a_handed_back_delay_or_mode_is_checked_against_the_global_one(
    tmp_path, streamer_bet, defaults_bet, submitted, message
):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        + streamer_bet
        + ")))]",
        defaults="StreamerSettings(bet=BetSettings(" + defaults_bet + "))",
        header=HEADER + BET_IMPORT + "DELAY = 4\nMODE = DelayMode.PERCENTAGE\n",
    )
    before = config.read_bytes()

    if message is None:
        update(config, "one", {"bet": submitted})
        bet = runtime_bet(config, "one")
        assert bet.delay_mode is DelayMode.PERCENTAGE
        assert bet.delay == 0.7
        return
    with pytest.raises(ConfigEditError, match=message):
        update(config, "one", {"bet": submitted})
    assert config.read_bytes() == before


def test_a_mode_handed_back_to_an_unreadable_global_one_takes_a_share(tmp_path):
    # Whatever the global mode is, a delay from 0 to 1 fits it.
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "delay_mode=DelayMode.FROM_END, delay=0.5)))]",
        defaults="StreamerSettings(bet=BetSettings(delay_mode=MODE))",
        header=HEADER + BET_IMPORT + "MODE = DelayMode.PERCENTAGE\n",
    )

    update(config, "one", {"bet": {"delay_mode": None}})

    assert "bet=BetSettings(delay=0.5)" in streamers_source(config)
    assert runtime_bet(config, "one").delay_mode is DelayMode.PERCENTAGE


def test_a_bet_field_the_dashboard_cant_change_cant_be_handed_back(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        "percentage=PERCENT)))]",
        header=HEADER + BET_IMPORT + "PERCENT = 9\n",
    )
    before = config.read_bytes()
    assert "bet.percentage" in streamer_of(config, "one")["locked"]
    assert "bet.percentage" not in streamer_of(config, "one")["inherited"]

    with pytest.raises(ConfigEditError, match="isn't a plain value"):
        update(config, "one", {"bet": {"percentage": None}})
    assert config.read_bytes() == before


def test_an_unreadable_literal_bet_field_can_be_handed_back(tmp_path):
    config = tmp_path / "config.py"
    write(
        config,
        '[Streamer("one", settings=StreamerSettings(bet=BetSettings('
        'percentage="9", max_points=5)))]',
        header=HEADER + BET_IMPORT,
    )
    assert "bet.percentage" in streamer_of(config, "one")["unknown"]

    update(config, "one", {"bet": {"percentage": None}})

    assert "bet=BetSettings(max_points=5)" in streamers_source(config)
