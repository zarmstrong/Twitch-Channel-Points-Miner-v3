"""A channel named like one of the miner's own analytics files keeps its chart
apart from that file (#621)."""

import ast
import json
import re
from pathlib import Path

import pytest

import TwitchChannelPointsMiner as package
from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.data_migration import (
    ANALYTICS_DATA_VERSION,
    migrate_analytics_directory,
)
from TwitchChannelPointsMiner.history.backfill import AnalyticsBackfill

REPORT_NAMES = ["dashboard_prefs", "drops_by_category", "now_watching"]
REPORT_TEXT = '{"drops": [], "marker": "the report"}'


@pytest.fixture
def analytics(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server_module.response_cache.clear()
    yield tmp_path
    server_module.response_cache.clear()


def mine(username, points=100):
    streamer = Streamer(username)
    streamer.channel_points = points
    streamer.persistent_series()
    return streamer


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_a_chart_never_touches_the_report_file(analytics, name):
    report = analytics / f"{name}.json"
    report.write_text(REPORT_TEXT, encoding="utf-8")

    streamer = mine(name)
    streamer.channel_points = 150
    streamer.persistent_series()

    assert report.read_text(encoding="utf-8") == REPORT_TEXT
    (chart,) = [path for path in analytics.iterdir() if path != report]
    # A "." is what no Twitch username, so no other channel's chart, can have.
    assert "." in chart.name.removesuffix(".json")
    series = json.loads(chart.read_text(encoding="utf-8"))["series"]
    assert [entry["y"] for entry in series] == [100, 150]


def test_other_channels_keep_their_file_name(analytics):
    mine("alice")
    mine("now_watching_")

    assert sorted(path.name for path in analytics.iterdir()) == [
        "alice.json",
        "now_watching_.json",
    ]


def test_every_username_has_its_own_file():
    from TwitchChannelPointsMiner.analytics_files import (
        REPORT_FILES,
        chart_file_name,
        chart_username,
    )

    usernames = [*REPORT_NAMES, "alice", "json", "channel", "now_watching_channel"]
    charts = [chart_file_name(username) for username in usernames]
    files = [*charts, *REPORT_FILES]

    assert [chart_username(chart) for chart in charts] == usernames
    assert [chart_username(report) for report in REPORT_FILES] == [None] * 3
    assert len({*files, *(f"{name}.temp" for name in files)}) == 2 * len(files)


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_the_startup_migration_covers_the_chart(analytics, name):
    mine(name)
    (chart,) = analytics.iterdir()
    data = json.loads(chart.read_text(encoding="utf-8"))
    del data["version"]
    chart.write_text(json.dumps(data), encoding="utf-8")

    assert migrate_analytics_directory(analytics) == 1

    migrated = json.loads(chart.read_text(encoding="utf-8"))
    assert migrated == {**data, "version": ANALYTICS_DATA_VERSION}


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_the_dashboard_shows_the_channel_under_its_own_name(analytics, name):
    (analytics / f"{name}.json").write_text(REPORT_TEXT, encoding="utf-8")
    mine(name)
    client = server_module.AnalyticsServer(password=None).app.test_client()

    (listed,) = client.get("/streamers").get_json()
    (everything,) = client.get("/json_all").get_json()
    chart = client.get(f"/json/{listed['name']}")

    assert (listed["name"], listed["points"]) == (f"{name}.json", 100)
    assert everything["name"] == name
    assert everything["data"]["series"][0]["y"] == 100
    assert chart.status_code == 200
    assert chart.get_json()["series"][0]["y"] == 100


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_deleting_the_channel_keeps_the_report_file(analytics, monkeypatch, name):
    import TwitchChannelPointsMiner.history as history_module

    deleted = []
    monkeypatch.setattr(
        history_module,
        "delete_streamer_history",
        lambda streamer, database_path, remove_source: (
            deleted.append(streamer),
            remove_source(),
        ),
    )
    report = analytics / f"{name}.json"
    report.write_text(REPORT_TEXT, encoding="utf-8")
    mine(name)

    assert server_module.delete_streamer_analytics(name).status_code == 204

    assert deleted == [name]
    assert list(analytics.iterdir()) == [report]
    assert report.read_text(encoding="utf-8") == REPORT_TEXT
    # With only the report left there is no such channel to read or delete.
    client = server_module.AnalyticsServer(password=None).app.test_client()
    assert client.get(f"/json/{name}").status_code == 404
    assert server_module.delete_streamer_analytics(name).status_code == 404


@pytest.mark.parametrize("name", REPORT_NAMES)
def test_history_imports_the_chart_not_the_report(analytics, name):
    backfill = AnalyticsBackfill.__new__(AnalyticsBackfill)
    backfill.analytics_path = str(analytics)
    backfill._folder_error_logged = False
    (analytics / f"{name}.json").write_text(REPORT_TEXT, encoding="utf-8")
    assert backfill._files() == {}

    mine(name)

    files = backfill._files()
    assert list(files) == [name]
    series = json.loads((analytics / files[name]).read_text(encoding="utf-8"))
    assert series["series"][0]["y"] == 100


def test_every_report_file_a_username_can_name_is_reserved():
    """A new report file in the analytics folder has to join REPORT_FILES."""

    from TwitchChannelPointsMiner.analytics_files import REPORT_FILES

    found = set()
    for path in Path(package.__file__).parent.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = {
            target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "join"
                and len(node.args) == 2
                and "analytics_path" in ast.unparse(node.args[0])
            ):
                continue
            name = node.args[1]
            value = (
                constants.get(name.id)
                if isinstance(name, ast.Name)
                else getattr(name, "value", None)
            )
            if isinstance(value, str) and re.fullmatch(r"\w+\.json", value):
                found.add(value)

    assert found == REPORT_FILES
