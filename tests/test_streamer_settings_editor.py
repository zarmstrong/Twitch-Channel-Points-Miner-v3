"""The Config tab's Configure dialog: reading and writing every streamer
setting, the bet settings included (config_editor.update_streamer)."""

import ast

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
from TwitchChannelPointsMiner.config_editor import (
    ConfigEditError,
    read_managed_web_config,
    update_managed_web_config,
)
from TwitchChannelPointsMiner.runner import _load_config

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
                # Unchanged from the inherited value: stays inherited.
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
        "bet=BetSettings(strategy=Strategy.MOST_VOTED, delay_mode=DelayMode.FROM_START, "
        "delay=2.5, filter_condition=FilterCondition(by=OutcomeKeys.TOTAL_USERS, "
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
    assert settings.bet.percentage is None
    assert settings.bet.delay_mode is DelayMode.FROM_START
    assert settings.bet.filter_condition.by == OutcomeKeys.TOTAL_USERS
    assert settings.bet.filter_condition.where is Condition.GT
    assert settings_of(config, "one")["bet"]["percentage"] == 7


def test_bet_fields_are_changed_in_place_keeping_comments(tmp_path):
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
                    by=OutcomeKeys.TOTAL_USERS, where=Condition.LTE, value=800
                ),  # few users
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
                filter_condition=FilterCondition(by=OutcomeKeys.ODDS, where=Condition.GTE, value=1.5),  # few users
                stealth_mode=True,
            ),
        ),
    ),
]
"""
    # Everything was imported already.
    assert config.read_text(encoding="utf-8").count("import") == 3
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

    # The dashboard shows the built-in 5 for the percentage it can't read.
    assert settings_of(config, "one")["bet"]["percentage"] == 5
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
            'strategy="SMART")))',
            "strategy for one",
        ),
    ],
    ids=["variable", "unpacked", "variable-field", "string-enum"],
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

    assert loaded_settings(config, "one").streak_only == 1
    assert loaded_settings(config, "one").streak_only is not True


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
