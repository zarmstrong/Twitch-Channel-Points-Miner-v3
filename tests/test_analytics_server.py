import base64
import errno
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.AnalyticsServer import (
    AnalyticsServer,
    BUILD_COMMIT_ENV_VAR,
    MAX_LOG_TAIL_BYTES,
    MINER_INSTANCE_HEADER,
    SHELL_BYPASS_COOKIE,
    SHELL_BYPASS_TOKEN_ENV_VAR,
    TTLResponseCache,
    UPDATE_DISMISSAL_COOKIE,
    bounded_log_start,
    filter_datas,
    get_streamer_summary,
    read_dashboard_prefs,
    seek_log_start,
    streamers_available,
)
from TwitchChannelPointsMiner.classes.Settings import Settings
from TwitchChannelPointsMiner.classes.entities.Bet import BetSettings
from TwitchChannelPointsMiner.classes.entities.Streamer import StreamerSettings


def test_ttl_response_cache_expires_after_ttl(monkeypatch):
    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    # Drive the clock directly: time.monotonic() on Windows ticks about every
    # 15.6 ms, so a real sleep just past the TTL can still read as unexpired.
    now = [1000.0]
    monkeypatch.setattr(analytics_module.time, "monotonic", lambda: now[0])
    cache = TTLResponseCache(ttl_seconds=60)

    cache.set("key", "payload")
    assert cache.get("key") == "payload"

    now[0] += 59
    assert cache.get("key") == "payload"

    now[0] += 1
    assert cache.get("key") is None


def test_ttl_response_cache_disabled_with_zero_ttl():
    cache = TTLResponseCache(ttl_seconds=0)

    cache.set("key", "payload")

    assert cache.get("key") is None


def test_ttl_response_cache_clear_drops_all_entries():
    cache = TTLResponseCache(ttl_seconds=60)

    cache.set("a", "1")
    cache.set("b", "2")
    cache.clear()

    assert cache.get("a") is None
    assert cache.get("b") is None


def test_ttl_response_cache_sweeps_expired_entries_on_set(monkeypatch):
    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    # A caller that varies its key per-request (e.g. keying on a file's
    # mtime, as /now_watching does) must not accumulate one entry forever -
    # once its old key has expired, the next unrelated set() call should
    # sweep it away rather than leaving it for a get() that will never come.
    now = [1000.0]
    monkeypatch.setattr(analytics_module.time, "monotonic", lambda: now[0])
    cache = TTLResponseCache(ttl_seconds=60)

    cache.set("now_watching:1", "a")
    now[0] += 60
    cache.set("now_watching:2", "b")
    cache.set("unrelated", "c")

    assert len(cache._entries) == 2
    assert "now_watching:1" not in cache._entries
    assert cache.get("now_watching:2") == "b"
    assert cache.get("unrelated") == "c"


def test_streamers_endpoint_uses_ttl_cache(monkeypatch, tmp_path):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "example.json").write_text(
        '{"series": [{"x": 10, "y": 100}]}', encoding="utf-8"
    )
    analytics_module.response_cache.clear()
    calls = []
    original_summary = analytics_module.get_streamer_summary

    def counting_summary(streamer):
        calls.append(streamer)
        return original_summary(streamer)

    monkeypatch.setattr(analytics_module, "get_streamer_summary", counting_summary)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    first = client.get("/streamers")
    second = client.get("/streamers")

    assert first.status_code == 200
    assert second.status_code == 200
    assert json_module.loads(first.get_data(as_text=True)) == json_module.loads(
        second.get_data(as_text=True)
    )
    # Second request must be served from cache without re-reading files.
    assert len(calls) == 1

    analytics_module.response_cache.clear()


def test_json_all_keeps_name_letters_that_spell_json(monkeypatch, tmp_path):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    for name in ["jackson", "sonja"]:
        (tmp_path / f"{name}.json").write_text(
            '{"series": [{"x": 10, "y": 100}]}', encoding="utf-8"
        )
    analytics_module.response_cache.clear()
    client = AnalyticsServer(password=None).app.test_client()

    response = client.get("/json_all")

    names = sorted(item["name"] for item in json_module.loads(response.get_data(True)))
    assert names == ["jackson", "sonja"]
    analytics_module.response_cache.clear()


def test_streamers_available_excludes_now_watching_file(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "example.json").write_text(
        '{"series": [{"x": 10, "y": 100}]}', encoding="utf-8"
    )
    (tmp_path / "now_watching.json").write_text("[]", encoding="utf-8")
    (tmp_path / "drops_by_category.json").write_text('{"drops": []}', encoding="utf-8")
    (tmp_path / "dashboard_prefs.json").write_text("{}", encoding="utf-8")

    assert streamers_available() == ["example.json"]


def test_now_watching_endpoint_missing_file_returns_empty_list(monkeypatch, tmp_path):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    analytics_module.response_cache.clear()
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/now_watching")

    assert response.status_code == 200
    assert json_module.loads(response.get_data(as_text=True)) == []
    analytics_module.response_cache.clear()


def test_now_watching_endpoint_round_trips_well_formed_file(monkeypatch, tmp_path):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    entries = [
        {"username": "alice", "reason": "drops", "game": "Foo", "channel_points": 10},
        {"username": "bob", "reason": "points", "game": None, "channel_points": 5},
    ]
    (tmp_path / "now_watching.json").write_text(
        json_module.dumps(entries), encoding="utf-8"
    )
    analytics_module.response_cache.clear()
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/now_watching")

    assert response.status_code == 200
    assert json_module.loads(response.get_data(as_text=True)) == entries
    analytics_module.response_cache.clear()


def test_now_watching_endpoint_malformed_json_degrades_to_empty_list(
    monkeypatch, tmp_path
):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "now_watching.json").write_text("not json", encoding="utf-8")
    analytics_module.response_cache.clear()
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/now_watching")

    assert response.status_code == 200
    assert json_module.loads(response.get_data(as_text=True)) == []
    analytics_module.response_cache.clear()


def test_now_watching_endpoint_undecodable_file_degrades_to_empty_list(
    monkeypatch, tmp_path
):
    # What an unclean shutdown can leave behind (#608): bytes that aren't
    # UTF-8 read like a malformed file, not as a 500.
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "now_watching.json").write_bytes(b"\xff\xfe[")
    analytics_module.response_cache.clear()
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/now_watching")

    assert response.status_code == 200
    assert json_module.loads(response.get_data(as_text=True)) == []
    analytics_module.response_cache.clear()


def test_now_watching_endpoint_uses_ttl_cache(monkeypatch, tmp_path):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    entries = [
        {"username": "alice", "reason": "badge", "game": "Foo", "channel_points": 1}
    ]
    now_watching_file = tmp_path / "now_watching.json"
    now_watching_file.write_text(json_module.dumps(entries), encoding="utf-8")
    analytics_module.response_cache.clear()

    calls = []
    original_open = open

    def counting_open(path, *args, **kwargs):
        if str(path) == str(now_watching_file):
            calls.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(analytics_module, "open", counting_open, raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    first = client.get("/now_watching")
    second = client.get("/now_watching")

    assert first.status_code == 200
    assert second.status_code == 200
    assert json_module.loads(first.get_data(as_text=True)) == entries
    assert json_module.loads(second.get_data(as_text=True)) == entries
    # Second request must be served from cache without re-reading the file.
    assert len(calls) == 1

    analytics_module.response_cache.clear()


def test_now_watching_endpoint_serves_fresh_data_after_file_update(
    monkeypatch, tmp_path
):
    import json as json_module

    from TwitchChannelPointsMiner.classes import AnalyticsServer as analytics_module

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    now_watching_file = tmp_path / "now_watching.json"
    now_watching_file.write_text(
        json_module.dumps([{"username": "alice"}]), encoding="utf-8"
    )
    analytics_module.response_cache.clear()
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    first = client.get("/now_watching")
    assert json_module.loads(first.get_data(as_text=True)) == [{"username": "alice"}]

    # Simulate the miner overwriting the file with a new mtime - the cache
    # is keyed on mtime specifically so this must not be served stale even
    # though the shared TTL has not expired.
    updated_mtime = os.path.getmtime(now_watching_file) + 5
    now_watching_file.write_text(
        json_module.dumps([{"username": "bob"}]), encoding="utf-8"
    )
    os.utime(now_watching_file, (updated_mtime, updated_mtime))

    second = client.get("/now_watching")
    assert json_module.loads(second.get_data(as_text=True)) == [{"username": "bob"}]

    analytics_module.response_cache.clear()


def test_bounded_log_start_caps_legacy_request_without_tail_bytes():
    file_size = MAX_LOG_TAIL_BYTES * 10

    assert bounded_log_start(file_size, 0) == file_size - MAX_LOG_TAIL_BYTES


def test_config_endpoints_require_analytics_authentication():
    server = AnalyticsServer(password=None)

    read_response = server.app.test_client().get("/config")
    response = server.app.test_client().post(
        "/config", json={"action": "add", "kind": "streamers", "value": "one"}
    )
    notification_response = server.app.test_client().post(
        "/config/notifications/discord/test"
    )

    assert read_response.status_code == 403
    assert response.status_code == 403
    assert notification_response.status_code == 403
    assert "analytics username and password" in read_response.get_json()["error"]


def test_analytics_beyond_localhost_requires_password_by_default():
    with pytest.raises(ValueError, match="requires a password"):
        AnalyticsServer(host="0.0.0.0", password=None)


def test_trust_proxy_auth_allows_non_loopback_bind_without_password():
    server = AnalyticsServer(host="0.0.0.0", password=None, trust_proxy_auth=True)

    assert server.password is None
    assert server.trust_proxy_auth is True


def test_trust_proxy_auth_allows_config_endpoint_without_password(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Settings, "config_path", str(tmp_path), raising=False)
    monkeypatch.setitem(
        __import__(
            "TwitchChannelPointsMiner.classes.AnalyticsServer", fromlist=["web_config"]
        ).web_config.__globals__,
        "read_managed_web_config",
        lambda _path: {"streamers": []},
    )
    server = AnalyticsServer(password=None, trust_proxy_auth=True)

    response = server.app.test_client().get("/config")

    assert response.status_code == 200
    assert response.get_json() == {"streamers": []}


def test_trust_proxy_auth_does_not_bypass_a_configured_password():
    server = AnalyticsServer(username="user", password="secret", trust_proxy_auth=True)

    response = server.app.test_client().get("/")

    assert response.status_code == 401


def test_trust_proxy_auth_loopback_bind_rejects_unlisted_host():
    # trust_proxy_auth does not disable the loopback DNS-rebinding guard: a
    # rebound page can't make its own Host header match an allowed name.
    server = AnalyticsServer(host="127.0.0.1", password=None, trust_proxy_auth=True)

    response = server.app.test_client().get(
        "/__host_guard_probe__",
        headers={
            "Host": "evil.example:54455",
            "Origin": "http://evil.example:54455",
            "X-Forwarded-Host": "evil.example:54455",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-For": "203.0.113.10",
        },
    )

    assert response.status_code == 403
    assert response.get_json()["error"].startswith("Unrecognized Host header.")


@pytest.mark.parametrize("trust_proxy_auth", [False, True])
def test_allowed_hosts_accepts_traefik_external_host_on_loopback(trust_proxy_auth):
    # Traefik keeps the browser's Host header, while Authelia is the only
    # authentication layer. A loopback bind must accept the explicitly
    # allowlisted host, with or without trust_proxy_auth.
    server = AnalyticsServer(
        host="127.0.0.1",
        password=None,
        trust_proxy_auth=trust_proxy_auth,
        allowed_hosts=["Miner.Example.com:443"],
    )

    response = server.app.test_client().get(
        "/__host_guard_probe__",
        headers={
            "Host": "miner.example.com",
            "X-Forwarded-Host": "miner.example.com",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "203.0.113.10",
        },
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "entry, expected",
    [
        ("miner.example.com", "miner.example.com"),
        (" Miner.Example.com:8443 ", "miner.example.com"),
        ("https://miner.example.com", "miner.example.com"),
        ("HTTPS://Miner.Example.com:443/dashboard/", "miner.example.com"),
        ("::1", "::1"),
        ("[::1]:54455", "::1"),
        ("2001:DB8::1", "2001:db8::1"),
        ("192.0.2.10", "192.0.2.10"),
        ("2001:db8:0:0:0:0:0:1", "2001:db8::1"),
        ("https://münchen.example.com/", "xn--mnchen-3ya.example.com"),
        ("https://faß.example/", "xn--fa-hia.example"),
        ("https://m%C3%BCnchen.example.com/", "xn--mnchen-3ya.example.com"),
        ("https://%6Diner.example.com/", "miner.example.com"),
        ("https://miner\u3002example.com/", "miner.example.com"),
        ("https://\uff4diner.example.com/", "miner.example.com"),
        ("https://mi\u00adner.example/", "miner.example"),
        ("https://mi\u200bner.example/", "miner.example"),
        ("https://192.168.257/", "192.168.1.1"),
        ("https://0300.0250.1.1/", "192.168.1.1"),
        ("https://miner.example/path\\file", "miner.example"),
        ("localhost.", "localhost."),
        ("https://192.0.2.10./", "192.0.2.10"),
        ("https://mi\u2061ner.example/", "miner.example"),
        ("https://0x/", "0.0.0.0"),
        ("https://0x.0x.0x.0x/", "0.0.0.0"),
        ("https://0xc0.0xa8.0x101/", "192.168.1.1"),
        ("https://\u03f2.example/", "xn--4xa.example"),
        ("https://\u1fb2.example/", "xn--uxa303l.example"),
    ],
)
def test_allowed_hosts_entries_normalize_to_the_host_name(entry, expected):
    server = AnalyticsServer(host="127.0.0.1", password=None, allowed_hosts=[entry])

    assert server.allowed_hosts == frozenset({expected})


@pytest.mark.parametrize(
    "entry, host_header",
    [
        ("2001:db8:0:0:0:0:0:1", "[2001:db8::1]:54455"),
        ("2001:db8::1", "[2001:db8:0:0:0:0:0:1]"),
        ("::ffff:192.0.2.10", "[::ffff:c000:20a]"),
        ("https://münchen.example.com/", "xn--mnchen-3ya.example.com"),
        ("https://m%C3%BCnchen.example.com/", "xn--mnchen-3ya.example.com"),
        ("https://%6Diner.example.com/", "miner.example.com"),
    ],
)
def test_allowed_hosts_entry_admits_the_host_a_client_sends(entry, host_header):
    server = AnalyticsServer(
        host="127.0.0.1",
        password=None,
        trust_proxy_auth=True,
        allowed_hosts=[entry],
    )
    client = server.app.test_client()

    response = client.get("/__host_guard_probe__", headers={"Host": host_header})

    assert response.status_code == 404


def test_allowed_hosts_entry_does_not_admit_the_idna_2003_spelling():
    server = AnalyticsServer(
        host="127.0.0.1",
        password=None,
        trust_proxy_auth=True,
        allowed_hosts=["faß.example"],
    )
    client = server.app.test_client()

    response = client.get("/__host_guard_probe__", headers={"Host": "fass.example"})

    assert response.status_code == 403


def test_allowed_hosts_warning_does_not_log_the_entry(caplog):
    entry = "https://demo:dummy-password@[bad]/?api_key=dummy-api-key"
    with caplog.at_level(logging.WARNING):
        server = AnalyticsServer(host="127.0.0.1", password=None, allowed_hosts=[entry])

    assert server.allowed_hosts == frozenset()
    assert "allowed_hosts" in caplog.text
    assert "dummy-password" not in caplog.text
    assert "dummy-api-key" not in caplog.text


@pytest.mark.parametrize("entry", ["https://faß.example/", "münchen.example.com"])
def test_allowed_hosts_skips_non_ascii_names_without_the_idna_package(
    entry, monkeypatch, caplog
):
    monkeypatch.setitem(sys.modules, "idna", None)

    with caplog.at_level(logging.WARNING):
        server = AnalyticsServer(host="127.0.0.1", password=None, allowed_hosts=[entry])

    assert server.allowed_hosts == frozenset()
    assert "allowed_hosts" in caplog.text


def test_allowed_hosts_url_entry_admits_its_host_not_the_scheme():
    # "https://miner.example.com" used to parse to the host name "https", so
    # the real host got a 403.
    server = AnalyticsServer(
        host="127.0.0.1",
        password=None,
        trust_proxy_auth=True,
        allowed_hosts=["https://miner.example.com"],
    )
    client = server.app.test_client()

    allowed = client.get("/__host_guard_probe__", headers={"Host": "miner.example.com"})
    rejected = client.get("/__host_guard_probe__", headers={"Host": "https"})

    assert allowed.status_code == 404
    assert rejected.status_code == 403


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "   ",
        "https://",
        "[not-an-ip]",
        "https://miner.example.com\\@attacker.example/",
        "https://miner example.com/",
        "https://%FF.example/",
        "miner example.com",
        "https://miner%3A443.example/",
    ],
)
def test_allowed_hosts_warns_about_and_skips_unusable_entries(entry, caplog):
    with caplog.at_level(logging.WARNING):
        server = AnalyticsServer(
            host="127.0.0.1",
            password=None,
            allowed_hosts=[entry, "miner.example.com"],
        )

    assert server.allowed_hosts == frozenset({"miner.example.com"})
    assert "allowed_hosts" in caplog.text
    assert "entry 1 of" in caplog.text


def test_trust_proxy_auth_rejects_cross_site_post():
    server = AnalyticsServer(host="0.0.0.0", password=None, trust_proxy_auth=True)

    response = server.app.test_client().post(
        "/config/restart",
        headers={"Host": "miner.example.com", "Origin": "https://evil.example"},
    )

    assert response.status_code == 403
    assert response.get_json()["error"] == "Cross-site request rejected."


def test_trust_proxy_auth_accepts_same_origin_traefik_post():
    server = AnalyticsServer(host="0.0.0.0", password=None, trust_proxy_auth=True)

    response = server.app.test_client().post(
        "/config/restart",
        headers={
            "Host": "miner.example.com",
            "Origin": "https://miner.example.com",
            "X-Forwarded-Host": "miner.example.com",
            "X-Forwarded-Proto": "https",
        },
    )

    # No on_restart callback in this test: passing the cross-site and config
    # gates is what matters, and the endpoint reports restart as unavailable.
    assert response.status_code == 503


def test_static_assets_are_served_without_authentication():
    # CSS/JS/images powering the UI, not account data - a browser resends
    # cached Basic Auth credentials automatically for these, but the
    # Windows shell's embedded iframe relies on a cookie that doesn't
    # reliably reach same-origin sub-resource requests there, which
    # previously left the page structure loading while every style, script,
    # and image 401'd and silently failed to apply.
    server = AnalyticsServer(username="user", password="secret")

    response = server.app.test_client().get(server.app.static_url_path + "/style.css")
    response.close()

    assert response.status_code == 200


def test_static_html_templates_still_require_authentication():
    # Regression test: the same assets folder backing the static route above
    # also holds full page templates (charts.html, windows_shell.html) -
    # unlike CSS/JS/images, these must not be exempted from auth just
    # because Flask happens to serve them through the "static" endpoint too.
    server = AnalyticsServer(username="user", password="secret")

    response = server.app.test_client().get(server.app.static_url_path + "/charts.html")

    assert response.status_code == 401


def test_dashboard_shows_version_update_banner_and_footer(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    monkeypatch.setattr(Settings, "latest_release_version", "3.8.0", raising=False)
    monkeypatch.setattr(
        Settings,
        "update_instructions",
        "Pull the latest image and recreate the container.",
        raising=False,
    )
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/")
    page = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'id="update-available-banner"' in page
    assert "Version 3.8.0 is available." in page
    assert "Pull the latest image and recreate the container." in page
    assert "Running version" in page
    assert "Upgrade available: 3.8.0" in page
    assert "Tkd-Alex" in page


def test_dashboard_footer_shows_build_commit_when_set(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    monkeypatch.setenv(BUILD_COMMIT_ENV_VAR, "abc1234")
    server = AnalyticsServer(password=None)

    page = server.app.test_client().get("/").get_data(as_text=True)

    assert "(abc1234)" in page


def test_dashboard_footer_omits_build_commit_when_unset(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    monkeypatch.delenv(BUILD_COMMIT_ENV_VAR, raising=False)
    server = AnalyticsServer(password=None)

    page = server.app.test_client().get("/").get_data(as_text=True)

    assert "(" not in page.split("Running version", 1)[1].split(".", 1)[0]


def test_dashboard_hides_banner_for_dismissed_version_but_keeps_footer(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    monkeypatch.setattr(Settings, "latest_release_version", "3.8.0", raising=False)
    monkeypatch.setattr(Settings, "update_instructions", "Upgrade now.", raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()
    client.set_cookie(UPDATE_DISMISSAL_COOKIE, "3.8.0")

    page = client.get("/").get_data(as_text=True)

    assert 'id="update-available-banner"' not in page
    assert "Upgrade available: 3.8.0" in page


def test_index_embeds_saved_dashboard_prefs_in_page(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "dashboard_prefs.json").write_text(
        '{"dark-mode": "false", "annotations": "true"}', encoding="utf-8"
    )
    server = AnalyticsServer(password=None)

    page = server.app.test_client().get("/").get_data(as_text=True)

    assert '"dark-mode": "false"' in page
    assert '"annotations": "true"' in page


def test_index_embeds_empty_prefs_when_none_saved_yet(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    server = AnalyticsServer(password=None)

    page = server.app.test_client().get("/").get_data(as_text=True)

    assert "var serverDashboardPrefs = {}" in page


def test_dashboard_prefs_endpoint_persists_a_new_value(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    response = client.post(
        "/dashboard_prefs", json={"key": "dark-mode", "value": "false"}
    )

    assert response.status_code == 200
    assert response.get_json() == {"dark-mode": "false"}
    assert read_dashboard_prefs() == {"dark-mode": "false"}


def test_dashboard_prefs_endpoint_removes_key_when_value_is_null(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "dashboard_prefs.json").write_text(
        '{"dark-mode": "false", "annotations": "true"}', encoding="utf-8"
    )
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    response = client.post("/dashboard_prefs", json={"key": "dark-mode", "value": None})

    assert response.status_code == 200
    assert response.get_json() == {"annotations": "true"}
    assert read_dashboard_prefs() == {"annotations": "true"}


def test_dashboard_prefs_endpoint_rejects_unknown_key(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    response = client.post(
        "/dashboard_prefs", json={"key": "not-a-real-pref", "value": "x"}
    )

    assert response.status_code == 400
    assert read_dashboard_prefs() == {}


def test_dashboard_prefs_endpoint_rejects_oversized_value(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    response = client.post(
        "/dashboard_prefs", json={"key": "dark-mode", "value": "x" * 1000}
    )

    assert response.status_code == 400
    assert read_dashboard_prefs() == {}


def test_dashboard_prefs_endpoint_without_analytics_path_is_a_harmless_noop(
    monkeypatch,
):
    monkeypatch.delattr(Settings, "analytics_path", raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    response = client.post("/dashboard_prefs", json={"key": "dark-mode", "value": "x"})

    assert response.status_code == 200


def test_read_dashboard_prefs_ignores_unexpected_keys_and_non_string_values(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "dashboard_prefs.json").write_text(
        '{"dark-mode": "true", "not-allowed": "x", "annotations": 1}',
        encoding="utf-8",
    )

    assert read_dashboard_prefs() == {"dark-mode": "true"}


def test_undecodable_dashboard_prefs_read_as_empty_and_a_save_rewrites_them(
    tmp_path, monkeypatch
):
    # What an unclean shutdown can leave behind (#608): bytes that aren't
    # UTF-8 read as no preferences, and the next save replaces them.
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "dashboard_prefs.json").write_bytes(b"\xff\xfe{")

    assert read_dashboard_prefs() == {}

    client = AnalyticsServer(password=None).app.test_client()
    response = client.post("/dashboard_prefs", json={"key": "dark-mode", "value": "1"})

    assert response.status_code == 200
    assert read_dashboard_prefs() == {"dark-mode": "1"}


def test_read_dashboard_prefs_defaults_to_empty_without_analytics_path(monkeypatch):
    monkeypatch.delattr(Settings, "analytics_path", raising=False)

    assert read_dashboard_prefs() == {}


def test_authenticated_config_writes_reach_the_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "config_path", str(tmp_path), raising=False)
    monkeypatch.setitem(
        __import__(
            "TwitchChannelPointsMiner.classes.AnalyticsServer", fromlist=["web_config"]
        ).web_config.__globals__,
        "update_managed_web_config",
        lambda _path, _payload: {"streamers": []},
    )
    server = AnalyticsServer(username="user", password="secret")

    response = server.app.test_client().post(
        "/config",
        json={"action": "add", "kind": "streamers", "value": "one"},
        headers={"Authorization": "Basic dXNlcjpzZWNyZXQ="},
    )

    assert response.status_code == 200


def test_shell_bypass_token_query_param_authenticates_and_sets_cookie(
    tmp_path, monkeypatch
):
    # Simulates the Windows desktop shell's embedded dashboard iframe: it
    # can't attach a custom Authorization header, so it authenticates once
    # via a query param carrying a token only its own launcher process set.
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    monkeypatch.setenv(SHELL_BYPASS_TOKEN_ENV_VAR, "shell-secret")
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()

    response = client.get("/streamers?shell_token=shell-secret")

    assert response.status_code == 200
    assert response.headers.get_all("Set-Cookie")
    assert f"{SHELL_BYPASS_COOKIE}=shell-secret" in response.headers["Set-Cookie"]


def test_shell_bypass_cookie_alone_authenticates_later_requests(tmp_path, monkeypatch):
    # The dashboard's own JS makes many same-origin fetch() calls that never
    # repeat the query param - only the cookie set on the first navigation
    # keeps those authenticated.
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    monkeypatch.setenv(SHELL_BYPASS_TOKEN_ENV_VAR, "shell-secret")
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()
    client.set_cookie(SHELL_BYPASS_COOKIE, "shell-secret")

    response = client.get("/streamers")

    assert response.status_code == 200


def test_shell_bypass_wrong_token_still_requires_basic_auth(monkeypatch):
    monkeypatch.setenv(SHELL_BYPASS_TOKEN_ENV_VAR, "shell-secret")
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()

    response = client.get("/streamers?shell_token=wrong-guess")

    assert response.status_code == 401


def test_shell_bypass_unset_never_authenticates_even_with_matching_query(monkeypatch):
    # Docker and a plain source checkout never set this env var - a client
    # guessing the query param name must gain nothing there.
    monkeypatch.delenv(SHELL_BYPASS_TOKEN_ENV_VAR, raising=False)
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()

    response = client.get("/streamers?shell_token=anything")

    assert response.status_code == 401


def test_bounded_log_start_honors_smaller_initial_tail():
    file_size = MAX_LOG_TAIL_BYTES * 10

    assert bounded_log_start(file_size, 0, tail_bytes=128 * 1024) == (
        file_size - (128 * 1024)
    )


def test_bounded_log_start_keeps_recent_incremental_position():
    file_size = MAX_LOG_TAIL_BYTES * 10
    position = file_size - 1024

    assert bounded_log_start(file_size, position) == position


def test_bounded_log_start_recovers_from_rotated_log_position():
    file_size = 4096

    assert bounded_log_start(file_size, file_size + 1) == 0


def test_seek_log_start_keeps_complete_line_at_boundary():
    log_file = BytesIO(b"first\nsecond\nthird\n")

    seek_log_start(log_file, 6, discard_partial_line=True)

    assert log_file.read() == b"second\nthird\n"


def test_seek_log_start_discards_partial_first_line():
    log_file = BytesIO(b"first\nsecond\nthird\n")

    seek_log_start(log_file, 8, discard_partial_line=True)

    assert log_file.read() == b"third\n"


def test_get_streamer_summary_uses_latest_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "example.json").write_text(
        '{"series": [{"x": 20, "y": 200}, {"x": 10, "y": 100}]}',
        encoding="utf-8",
    )

    assert get_streamer_summary("example.json") == {
        "points": 200,
        "last_activity": 20,
    }


# Entries of one second as recorded, and the order that ends on the current
# balance. Two payouts of the same second can be recorded in reverse.
SAME_SECOND_ENTRIES = pytest.mark.parametrize(
    "recorded, ordered",
    [
        (
            [(100, "Watch"), (150, "Claim")],
            [(100, "Watch"), (150, "Claim")],
        ),
        (
            [(150, "Claim"), (100, "Watch")],
            [(100, "Watch"), (150, "Claim")],
        ),
        (
            [(150, "Watch"), (100, "Spent")],
            [(150, "Watch"), (100, "Spent")],
        ),
        (
            [(150, "Watch"), (100, "Spent"), (160, "Claim"), (110, "Watch")],
            [(150, "Watch"), (100, "Spent"), (110, "Watch"), (160, "Claim")],
        ),
    ],
    ids=["payouts", "payouts-reversed", "spend", "spend-then-reversed-payouts"],
)


def _entries_at(x, entries):
    return [{"x": x, "y": y, "z": z} for y, z in entries]


@SAME_SECOND_ENTRIES
def test_get_streamer_summary_uses_current_balance_of_the_same_second(
    tmp_path, monkeypatch, recorded, ordered
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    series = _entries_at(1000, [(900, "Watch")]) + _entries_at(2000, recorded)
    (tmp_path / "example.json").write_text(
        json.dumps({"series": series}), encoding="utf-8"
    )

    assert get_streamer_summary("example.json") == {
        "points": ordered[-1][0],
        "last_activity": 2000,
    }


def test_get_streamer_summary_handles_invalid_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "broken.json").write_text("not json", encoding="utf-8")

    assert get_streamer_summary("broken.json") == {
        "points": 0,
        "last_activity": 0,
    }


def test_get_streamer_summary_handles_non_list_series(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "broken-series.json").write_text('{"series": 123}', encoding="utf-8")

    assert get_streamer_summary("broken-series.json") == {
        "points": 0,
        "last_activity": 0,
    }


def test_get_streamer_summary_ignores_non_numeric_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "malformed-series.json").write_text(
        '{"series": [{"x": "later", "y": 999}, {"x": 10, "y": "bad"}]}',
        encoding="utf-8",
    )

    assert get_streamer_summary("malformed-series.json") == {
        "points": 0,
        "last_activity": 10,
    }


def test_filter_datas_filters_and_sorts_chart_records():
    data = {
        "series": [
            {"x": 2000, "y": 20, "z": "Watch"},
            {"x": 1000, "y": 10, "z": "Watch"},
            {"x": 3000, "y": 30, "z": "Watch"},
        ],
        "annotations": [
            {"x": 2500, "label": "later"},
            {"x": 1500, "label": "earlier"},
        ],
    }

    result = filter_datas(None, None, data)

    assert [entry["x"] for entry in result["series"]] == [1000, 2000, 3000]
    assert [entry["x"] for entry in result["annotations"]] == [1500, 2500]


@SAME_SECOND_ENTRIES
def test_filter_datas_ends_the_same_second_on_the_current_balance(recorded, ordered):
    # The older second is recorded last: time still comes first.
    data = {"series": _entries_at(2000, recorded) + _entries_at(1000, [(900, "Watch")])}

    result = filter_datas(None, None, data)

    assert result["series"] == _entries_at(1000, [(900, "Watch")]) + _entries_at(
        2000, ordered
    )


def test_a_spend_of_another_second_does_not_split_same_second_payouts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    second = FILTER_DAY_START_MS - 1000
    series = (
        _entries_at(second, [(150, "Claim")])
        + _entries_at(second - 1000, [(50, "Spent")])
        + _entries_at(second, [(100, "Watch")])
    )
    (tmp_path / "example.json").write_text(
        json.dumps({"series": series}), encoding="utf-8"
    )

    assert get_streamer_summary("example.json")["points"] == 150
    chart = filter_datas(None, None, {"series": list(series)})["series"]
    assert [entry["y"] for entry in chart] == [50, 100, 150]
    no_stream = filter_datas(FILTER_DAY, FILTER_DAY, {"series": list(series)})
    assert [entry["y"] for entry in no_stream["series"]] == [150, 150]


# filter_datas reads its dates as local time. A date near 1970 makes CPython
# look up a time before the epoch east of UTC, which Windows refuses (#405).
FILTER_DAY = "2020-01-02"
FILTER_DAY_START_MS = int(datetime(2020, 1, 2).timestamp() * 1000)
FILTER_DAY_END_MS = int(datetime(2020, 1, 2, 23, 59, 59).timestamp() * 1000)


def test_filter_datas_builds_no_stream_line_from_prior_balance():
    data = {
        "series": [
            {"x": FILTER_DAY_START_MS - 2000, "y": 10, "z": "Watch"},
            {"x": FILTER_DAY_START_MS - 1000, "y": 20, "z": "Watch"},
        ]
    }

    result = filter_datas(FILTER_DAY, FILTER_DAY, data)

    assert [entry["y"] for entry in result["series"]] == [20, 20]
    assert [entry["x"] for entry in result["series"]] == [
        FILTER_DAY_START_MS,
        FILTER_DAY_END_MS,
    ]
    assert all(entry["z"] == "No Stream" for entry in result["series"])


@SAME_SECOND_ENTRIES
def test_filter_datas_no_stream_line_uses_current_balance_of_the_same_second(
    recorded, ordered
):
    data = {"series": _entries_at(FILTER_DAY_START_MS - 1000, recorded)}

    result = filter_datas(FILTER_DAY, FILTER_DAY, data)

    assert [(entry["y"], entry["z"]) for entry in result["series"]] == [
        (ordered[-1][0], "No Stream"),
        (ordered[-1][0], "No Stream"),
    ]


def test_filter_datas_handles_non_list_series_and_annotations():
    result = filter_datas(
        None,
        None,
        {"series": 123, "annotations": {"x": 1000}},
    )

    assert result == {"series": [], "annotations": []}


def test_filter_datas_handles_non_dict_document():
    assert filter_datas(None, None, [{"x": 1000}]) == {
        "series": [],
        "annotations": [],
    }


def test_filter_datas_defaults_missing_prior_balance_to_zero():
    result = filter_datas(
        FILTER_DAY,
        FILTER_DAY,
        {"series": [{"x": FILTER_DAY_START_MS - 1000, "z": "Watch"}]},
    )

    assert [entry["y"] for entry in result["series"]] == [0, 0]


def test_filter_datas_ignores_malformed_numeric_fields():
    result = filter_datas(
        FILTER_DAY,
        FILTER_DAY,
        {
            "series": [
                {"x": "bad", "y": 999},
                {"x": FILTER_DAY_START_MS - 1000, "y": "bad"},
            ],
            "annotations": [
                {"x": "bad", "label": "invalid"},
                {"x": FILTER_DAY_START_MS + 12 * 3600 * 1000, "label": "valid"},
            ],
        },
    )

    assert [entry["y"] for entry in result["series"]] == [0, 0]
    assert [entry["label"] for entry in result["annotations"]] == ["valid"]


def test_points_tab_reapplies_annotations_after_becoming_visible():
    script_path = Path(__file__).resolve().parents[1] / "assets" / "script.js"
    script = script_path.read_text(encoding="utf-8")
    switch_tab = script.split("function switchDashboardTab", 1)[1].split(
        "var startDate", 1
    )[0]

    assert "requestAnimationFrame" in switch_tab
    assert "renderPointsChart();" in switch_tab
    assert "chartRendered" in switch_tab

    assert "chart.render().then" in script
    assert "switchDashboardTab(savedDashboardTab);" in script
    assert "!chartRendered || $('#points-panel').is(':hidden')" in script
    assert 'pointSeries = response["series"] || [];' in script


def test_now_watching_widget_jumps_to_drops_tab_on_click():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )

    assert "function getNowWatching()" in script
    assert "function renderNowWatching(entries)" in script
    assert "'./now_watching'" in script

    render_now_watching = script.split("function renderNowWatching", 1)[1].split(
        "function getNowWatching", 1
    )[0]

    assert "switchDashboardTab('drops');" in render_now_watching
    # The now-watching game (from the live stream) and drop categories (keyed
    # by the drop campaign's game) can diverge, so the click resolves the
    # actual category via findDropCategoryForNowWatching(...) rather than
    # trusting entry.game directly.
    assert "findDropCategoryForNowWatching(entry)" in render_now_watching
    assert "if (matchedCategory) {" in render_now_watching
    assert "changeDropCategory(matchedCategory);" in render_now_watching
    # A drops/badge entry with no known game (entry.game is null) must not
    # be wired to changeDropCategory(null), which would corrupt the saved
    # Drops-tab category selection.
    assert "&& entry.game)" in render_now_watching

    # Pending watch streaks are reported separately from points so the widget
    # names the reason the channel actually holds a watch slot.
    assert "entry.reason === 'streak'" in render_now_watching
    assert "for watch streak" in render_now_watching

    assert "function findDropCategoryForNowWatching(entry)" in script
    resolver = script.split("function findDropCategoryForNowWatching", 1)[1].split(
        "function changeDropCategory", 1
    )[0]
    # Falls back to matching by streamer when the game strings don't line up,
    # since drop records carry a reliable streamer field regardless of which
    # "game" string diverged.
    assert "drop.streamer === entry.username" in resolver
    assert "return null;" in resolver


def test_points_chart_translates_logger_month_token_for_apexcharts():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )

    assert "function toApexDateFormat(format)" in script
    assert "return format.replace(/mm/g, 'MM');" in script
    assert "format: chartDateFormat" in script
    assert "format: `${chartDateFormat} HH:mm:ss`" in script


def test_analytics_error_clears_only_after_both_endpoints_recover():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )

    assert "var pointsLoaded = false;" in script
    assert "var dropsLoaded = false;" in script
    clear_error = script.split("function clearAnalyticsLoadError", 1)[1].split(
        "function switchDashboardTab", 1
    )[0]
    assert "pointsLoaded && dropsLoaded" in clear_error
    assert "$('#analytics-load-error').text('').hide();" in clear_error

    points_request = script.split("function getStreamers", 1)[1].split(
        "function renderStreamers", 1
    )[0]
    assert "pointsLoaded = true;" in points_request
    assert "pointsLoaded = false;" in points_request

    drops_request = script.split("function getDropsByCategory", 1)[1].split(
        "function getDropTimestamp", 1
    )[0]
    assert "dropsLoaded = true;" in drops_request
    assert "dropsLoaded = false;" in drops_request


def test_analytics_external_blank_links_prevent_reverse_tabnabbing():
    template = (
        Path(__file__).resolve().parents[1] / "assets" / "charts.html"
    ).read_text(encoding="utf-8")
    blank_links = re.findall(r'<a\b[^>]*target="_blank"[^>]*>', template)

    assert blank_links
    assert all('rel="noopener noreferrer"' in link for link in blank_links)


def test_logs_tab_is_lazily_loaded_and_starts_hidden_for_new_users():
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")

    assert 'id="tab-logs"' in template
    assert 'id="logs-panel" style="display: none;"' in template
    assert 'id="log"' not in template
    assert "var logsLoaded = false;" in script

    switch_tab = script.split("function switchDashboardTab", 1)[1].split(
        "\nvar startDate", 1
    )[0]
    assert "$('#logs-panel').toggle(isLogs);" in switch_tab
    assert "if (isLogs && !logsLoaded) startLogPolling();" in switch_tab

    start_polling = script.split("function startLogPolling()", 1)[1].split(
        "\nfunction showAnalyticsLoadError", 1
    )[0]
    assert "if (logsLoaded) return;" in start_polling
    assert "logsLoaded = true;" in start_polling


def test_url_hash_overrides_saved_dashboard_tab():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )
    ready_fn = script.split("$(document).ready(function ()", 1)[1].split(
        "$('#auto-update-log').click", 1
    )[0]

    assert "window.location.hash" in ready_fn
    assert "['points', 'drops', 'config', 'logs'].includes(requestedTab)" in ready_fn
    assert "savedDashboardTab = requestedTab;" in ready_fn


def test_log_polling_retries_after_transient_rollover_failure():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )
    get_log = script.split("function getLog()", 1)[1].split(
        "\nfunction startLogPolling", 1
    )[0]
    retry = get_log.split(".always(function ()", 1)[1]

    assert ".done(function (data, _status, xhr)" in get_log
    assert "setTimeout(getLog, logPollInterval);" in retry
    assert "autoUpdateLog" in retry


def test_dark_theme_keeps_config_panel_headings_readable():
    stylesheet = (
        Path(__file__).resolve().parents[1] / "assets" / "dark-theme.css"
    ).read_text(encoding="utf-8")

    assert "#config-panel .title" in stylesheet
    assert (
        "color: #fff;"
        in stylesheet.split("#config-panel .title", 1)[1].split("}", 1)[0]
    )
    assert "#config-panel .config-item-name" in stylesheet
    assert "#config-panel .config-item strong" in stylesheet
    assert "#config-panel .input::placeholder" in stylesheet


def test_config_messages_render_as_dismissible_toasts():
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")

    assert 'id="toast-container"' in template
    assert "config-message" not in template
    assert "configMessageTimeout" not in script

    show_message = script.split("function showConfigMessage", 1)[1].split(
        "\nfunction loadWebConfig", 1
    )[0]
    assert "$('#toast-container').append(toast);" in show_message
    assert "toast-close" in show_message
    # Success toasts auto-dismiss; errors persist until the user closes them.
    auto_dismiss_branch = show_message.split("if (!isError)", 1)[1]
    assert "setTimeout(dismiss, 5000);" in auto_dismiss_branch


def test_config_ui_exposes_requested_management_controls():
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")

    for selector in (
        "category-settings-form",
        "source-settings-form",
        "logging-settings-form",
        "update-settings-form",
        "notification-settings",
        "restart-miner",
    ):
        assert f'id="{selector}"' in template
    assert "reorder_categories" in script
    assert "remove-streamer" in script
    assert "web-config.json" not in template
    assert (
        "Dashboard changes are written directly to <code>config.py</code>" in template
    )
    assert "data-secret" in script
    assert "Configured — leave blank to keep" in script
    assert "test-notification" in script
    assert "update_check" in template.lower().replace("-", "_")
    assert "update_updates" in script
    assert 'id="android-login-enabled"' in template
    assert "TWITCH_ANDROID_LOGIN" in template
    assert "update_login" in script
    assert "interval_hours: startupOnly ? undefined" in script
    assert "/config/notifications/${encodeURIComponent(provider)}/test" in script
    assert "reorder_streamers" in script
    assert "Sortable.create" in script
    assert "/config/restart" in script


def test_config_restart_route_requests_miner_restart():
    calls = []
    server = AnalyticsServer(
        username="user", password="secret", on_restart=lambda: calls.append(True)
    )

    response = server.app.test_client().post(
        "/config/restart",
        headers={"Authorization": "Basic dXNlcjpzZWNyZXQ="},
    )

    assert response.status_code == 202
    # The page waits for a process other than the one named here, so the 202
    # itself must carry it.
    assert response.headers[MINER_INSTANCE_HEADER] == server.instance_id
    # The request lands on a timer so the response flushes before the process
    # is exec'd; wait out the grace period.
    deadline = time.time() + 3
    while not calls and time.time() < deadline:
        time.sleep(0.05)
    assert calls == [True]


def test_config_restart_without_callback_reports_unavailable():
    server = AnalyticsServer(username="user", password="secret")

    response = server.app.test_client().post(
        "/config/restart",
        headers={"Authorization": "Basic dXNlcjpzZWNyZXQ="},
    )

    assert response.status_code == 503


def test_config_restart_requires_authentication():
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post("/config/restart")

    assert response.status_code == 403


def test_streamer_dialog_has_a_field_for_every_streamer_setting():
    # The Configure dialog edits every StreamerSettings and BetSettings
    # option; tests/js/streamer-settings.test.js covers what each field saves.
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    dialog = template.split('id="streamer-settings-modal"', 1)[1].split("</form>", 1)[0]
    names = set(re.findall(r'name="([a-z_]+)"', dialog))

    for setting in StreamerSettings.__slots__:
        if setting != "bet":
            assert setting in names, setting
    for setting in BetSettings.__slots__:
        if setting != "filter_condition":
            assert f"bet_{setting}" in names, setting
    assert {"filter_enabled", "filter_by", "filter_where", "filter_value"} <= names
    # It is a page-level dialog, outside the Config tab's edit tracking.
    assert template.index('id="streamer-settings-modal"') > template.index("</footer>")
    assert page_script_loaded_before(template, "streamer_settings.js", "script.js")


def test_streamer_dialog_says_a_bet_value_set_there_is_pinned():
    # A bet value submitted for a field the streamer inherits is written to
    # its entry even when it equals the global one (pin_bet in
    # config_editor._write_streamers), so the dialog says so, for the fields
    # with a Global default choice only: the filter has none.
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    dialog = template.split('id="streamer-settings-modal"', 1)[1].split("</form>", 1)[0]
    hint = dialog.split('id="streamer-settings-pinned-hint"', 1)[1].split("</p>", 1)[0]
    text = re.sub(r"<[^>]+>", "", hint)

    assert "even when it equals the global one" in text
    assert "no longer follows later changes to streamer_settings" in text
    assert "empty the box or choose Global default, and save" in text
    # It sits in Predictions, after the paragraph about Global default.
    predictions = dialog.split("<legend>Predictions</legend>", 1)[1]
    assert predictions.index("Global default</strong> choice takes") < (
        predictions.index('id="streamer-settings-pinned-hint"')
    )
    assert predictions.index('id="streamer-settings-pinned-hint"') < (
        predictions.index('name="filter_enabled"')
    )
    from TwitchChannelPointsMiner.config_editor import BET_INHERITABLE_FIELDS

    assert "filter_condition" not in BET_INHERITABLE_FIELDS


def page_script_loaded_before(template, first, second):
    return template.index(f"filename='{first}'") < template.index(
        f"filename='{second}'"
    )


def test_web_config_lists_support_drag_and_drop_reordering():
    root = Path(__file__).resolve().parents[1]
    template = (root / "assets" / "charts.html").read_text(encoding="utf-8")
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")

    assert "sortablejs" in template.lower()

    make_sortable_fn = script.split("function makeSortable", 1)[1].split(
        "\nfunction renderConfiguredStreamers", 1
    )[0]
    assert "Sortable.create(containerEl" in make_sortable_fn
    assert "handle: '.drag-handle'" in make_sortable_fn
    assert "ghostClass: 'sortable-ghost'" in make_sortable_fn
    # Dropping a row back where it started still fires onEnd -- must not
    # save when nothing actually moved.
    assert "evt.oldIndex !== evt.newIndex" in make_sortable_fn

    streamers_fn = script.split("function renderConfiguredStreamers", 1)[1].split(
        "\nfunction renderConfiguredCategories", 1
    )[0]
    assert "makeSortable(container[0]" in streamers_fn
    assert "action: 'reorder_streamers'" in streamers_fn

    categories_fn = script.split("function renderConfiguredCategories", 1)[1].split(
        "\nvar SOURCE_LABELS", 1
    )[0]
    assert "makeSortable(container[0]" in categories_fn
    assert "action: 'reorder_categories'" in categories_fn
    # The up/down buttons are gone -- reordering is drag-only.
    assert "move-category-up" not in script
    assert "move-category-down" not in script

    sources_fn = script.split("function renderSourceSettings", 1)[1].split(
        "\nfunction showConfigMessage", 1
    )[0]
    assert "makeSortable(container[0]" in sources_fn

    save_sources_fn = script.split("function saveSourceSettings", 1)[1].split(
        "\nfunction saveLoggingSettings", 1
    )[0]
    assert "order:" in save_sources_fn
    assert "data('source-row')" in save_sources_fn


def test_failed_config_update_resyncs_from_server():
    script = (Path(__file__).resolve().parents[1] / "assets" / "script.js").read_text(
        encoding="utf-8"
    )
    # A failed write (e.g. a dropped reorder) must not leave the DOM showing
    # an order/state that was never actually saved: the request queue
    # (createConfigRequests() in config_edits.js, tested in
    # tests/js/config-edits.test.js) reloads the tab after a failed action,
    # and reports the reload like loadWebConfig() does.
    requests = script.split("var configRequests = createConfigRequests({", 1)[1].split(
        "\n});", 1
    )[0]
    assert (
        "reloaded: function (result) {\n        reportConfigLoad(result);" in requests
    )
    assert "configRequests.load().then(reportConfigLoad)" in script


def _script_function(script, name):
    body = script.split(f"\nfunction {name}(", 1)[1]
    return body.split("\nfunction ", 1)[0]


def test_config_tab_redraw_keeps_unsaved_edits():
    # Issue #427: a save redraws the Config tab from its reply. Every field
    # it sets must go through the edit tracking (assets/config_edits.js,
    # tested in tests/js/config-edits.test.js), so unsaved edits in other
    # sections survive.
    root = Path(__file__).resolve().parents[1]
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")
    page = (root / "assets" / "charts.html").read_text(encoding="utf-8")

    assert page.index("filename='config_edits.js'") < page.index("filename='script.js'")
    # Typing or changing any Config tab field marks it edited.
    assert "$('#config-panel').on('input change', 'input, select'" in script
    assert "configEdits.mark(editKeyOf(this));" in script

    # Rebuilt rows get the user's own elements back: rebuildRows(),
    # elementFields() and putBackElement() in config_edits.js. The old rows
    # are detached, not emptied, and put back if the rebuild throws.
    assert "elementFields($(container).find('[data-edit-key]').get())" in (
        _script_function(script, "configFields")
    )
    rebuild = _script_function(script, "rebuildConfigRows")
    assert "rebuildRows(configEdits, {" in rebuild
    assert "return configFields(container);" in rebuild
    assert "return container.children().detach();" in rebuild
    assert "container.empty().append(old);" in rebuild
    assert "old.remove();" in rebuild

    # A field is drawn only when the tracker says it wasn't edited.
    assert "configEdits.show(editKeyOf(field[0])" in _script_function(
        script, "showConfigValue"
    )

    render = _script_function(script, "renderWebConfig")
    # Rebuilt rows give the focus back to the field that had it, and a list
    # whose redraw throws is marked stale (drawConfigList()).
    for container in (
        "configured-streamers",
        "source-settings-list",
        "notification-settings",
    ):
        assert (
            f"var container = $('#{container}');\n"
            "        drawConfigList(container, " in render
        ), container
    assert render.count("keepConfigFocus(container, function () {") == 3
    assert "drawConfigList($('#configured-categories'), " in render
    for field in (
        "category-limit",
        "category-sort",
        "category-refresh",
        "category-drops-enabled",
        "category-drops-override-streamers",
        "console-log-level",
        "file-log-level",
        "daily-report-enabled",
        "daily-report-time",
        "update-check-enabled",
        "update-check-interval",
        "update-check-startup-only",
        "android-login-enabled",
    ):
        assert f"showConfigValue('#{field}'" in render, field
    # No field is set directly.
    assert not re.search(r"\$\('#[\w-]+'\)\s*\.(val|prop)\(", render)

    history = _script_function(script, "renderHistorySettings")
    # The comparison baseline is always config.py's, even for kept fields.
    assert history.index(
        "loadedHistorySettings = normalizeHistorySettings(history);"
    ) < history.index("showConfigValue('#history-retention-days'")
    assert "showConfigValue('#history-import-analytics'" in history

    # Rows the tab rebuilds get the user's values back.
    # A list whose redraw throws keeps its old rows: none is emptied first.
    for name in (
        "renderConfiguredStreamers",
        "renderConfiguredCategories",
        "renderSourceSettings",
        "renderNotificationSettings",
    ):
        assert "rebuildConfigRows(container, function (" in _script_function(
            script, name
        ), name
    for name in (
        "renderConfiguredStreamers",
        "buildConfiguredStreamers",
        "renderConfiguredCategories",
        "buildConfiguredCategories",
        "renderSourceSettings",
        "renderNotificationSettings",
        "drawNotificationCard",
    ):
        assert ".empty()" not in _script_function(script, name), name

    # Each save names the section it sends, so only its edits are cleared.
    for name in (
        "saveCategorySettings",
        "saveSourceSettings",
        "saveLoggingSettings",
        "saveUpdateSettings",
        "saveLoginSettings",
        "saveHistorySettings",
    ):
        assert "button, this);" in _script_function(script, name), name
    assert "button, card);" in _script_function(script, "saveNotificationSettings")
    assert "configRequests.save(payload, keys, saveOptions)" in _script_function(
        script, "updateWebConfig"
    )

    # Every /config request goes through the one queue, so replies are drawn
    # in order: the reload after a lost save names its request id.
    assert script.count("url: '/config'") == 1
    assert (
        script.count(
            "url: requestId ? `/config?request_id=${encodeURIComponent(requestId)}`"
            " : '/config',"
        )
        == 1
    )
    assert "$.getJSON('/config')" not in script
    # A request that never answers can't hold up the queue.
    assert "timeoutMs: CONFIG_REQUEST_TIMEOUT_MS," in script
    assert "configRequests.load()" in _script_function(script, "loadWebConfig")
    assert "configRequests.save(" in _script_function(script, "addWebConfigValue")
    # A request with no answer may still have been applied: it reloads rather
    # than reporting a plain failure. A reply that couldn't be drawn is
    # reported after the save's own message.
    for name in ("updateWebConfig", "addWebConfigValue"):
        body = _script_function(script, name)
        assert "if (configOutcomeUnknown(xhr)) {" in body, name
        assert "reportConfigRenderError(result);" in body, name
    assert "reportConfigRenderError(result);" in _script_function(
        script, "reportConfigLoad"
    )


def test_notification_forms_do_not_nest_two_column_grids():
    stylesheet = (
        Path(__file__).resolve().parents[1] / "assets" / "style.css"
    ).read_text(encoding="utf-8")
    notification_fields = stylesheet.split(".notification-fields {", 1)[1].split(
        "}", 1
    )[0]

    assert "grid-template-columns: minmax(0, 1fr);" in notification_fields
    assert ".notification-config" in stylesheet
    assert ".notification-fields .input" in stylesheet
    assert "min-width: 0;" in stylesheet


def test_stale_config_list_dims_its_disabled_controls():
    root = Path(__file__).resolve().parents[1]
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")
    stylesheet = (root / "assets" / "style.css").read_text(encoding="utf-8")

    assert "toggleClass('config-list-stale', stale)" in script
    dimmed = stylesheet.split(".config-list-stale .drag-handle {", 1)[1].split("}", 1)[
        0
    ]
    assert "opacity: 0.5;" in dimmed
    assert ".config-list-stale .remove-streamer," in stylesheet
    assert ".config-list-stale .remove-category," in stylesheet
    locked = stylesheet.split(".config-list-stale .drag-handle:active {", 1)[1].split(
        "}", 1
    )[0]
    assert "cursor: not-allowed;" in locked


def test_notification_events_use_clickable_capsules():
    root = Path(__file__).resolve().parents[1]
    script = (root / "assets" / "script.js").read_text(encoding="utf-8")
    stylesheet = (root / "assets" / "style.css").read_text(encoding="utf-8")

    assert "config.notification_event_options" in script
    assert "event-capsules" in script
    assert "event-capsule" in script
    assert "aria-pressed" in script
    assert '.event-capsule[aria-pressed="true"]' in script
    assert ".event-capsules" in stylesheet


def test_read_json_hides_parser_details_for_a_corrupt_file(monkeypatch, tmp_path):
    from flask import Flask

    from TwitchChannelPointsMiner.classes.AnalyticsServer import read_json

    (tmp_path / "broken.json").write_text('{"series": [1, 2', encoding="utf-8")
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    with Flask(__name__).test_request_context("/json/broken"):
        response = read_json("broken")
        body = response.get_data(as_text=True)
        data = read_json("broken", return_response=False)

    assert response.status_code == 500
    assert "could not be read" in body
    # json.JSONDecodeError text ("Expecting ... line 1 column ...") stays in
    # the log only.
    assert "line 1" not in body and "Expecting" not in body
    assert data == {"error": "Analytics data in 'broken.json' could not be read."}


@pytest.mark.parametrize(
    "content",
    ["[]", "null", "5", '"text"', '{"series": {}}', '{"annotations": null}'],
)
def test_streamer_file_of_the_wrong_shape_reads_as_empty(
    monkeypatch, tmp_path, content
):
    # Until the streamer's next write sets such a file aside (#620), the
    # dashboard shows it like a streamer without data.
    from flask import Flask

    from TwitchChannelPointsMiner.classes.AnalyticsServer import read_json

    (tmp_path / "broken.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)

    with Flask(__name__).test_request_context("/json/broken?startDate=2026-12-01"):
        response = read_json("broken")

    assert response.status_code == 200
    data = json.loads(response.get_data(as_text=True))
    assert (data["series"], data["annotations"]) == ([], [])
    assert get_streamer_summary("broken") == {"points": 0, "last_activity": 0}


def _get_drops_by_category(monkeypatch, tmp_path, content):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "drops_by_category.json").write_text(content, encoding="utf-8")
    client = AnalyticsServer(password=None).app.test_client()
    response = client.get("/drops_by_category")
    assert response.status_code == 200
    return json.loads(response.get_data(as_text=True))


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "null",
        "5",
        '"text"',
        "{}",
        '{"drops": null}',
        '{"drops": {"a": 1}}',
        '{"drops": [1, null, "text", []]}',
    ],
)
def test_drops_file_without_readable_rows_reads_as_empty(
    monkeypatch, tmp_path, content
):
    # Until the miner's next write sets a file of the wrong shape aside
    # (#645), the Drops tab shows it like a file it can't decode.
    data = _get_drops_by_category(monkeypatch, tmp_path, content)

    assert data == {"categories": {}, "drops": []}
    # The dashboard only reads the file: moving it is left to the miner.
    assert os.listdir(tmp_path) == ["drops_by_category.json"]
    assert (tmp_path / "drops_by_category.json").read_text(encoding="utf-8") == content


def test_drops_endpoint_shows_the_rows_beside_items_that_are_not_rows(
    monkeypatch, tmp_path
):
    foo = {"drop_id": "a", "category": "Foo"}
    bar = {"drop_id": "b", "category": "Bar"}
    content = json.dumps({"version": 1, "drops": [1, foo, None, "text", [foo], bar]})

    data = _get_drops_by_category(monkeypatch, tmp_path, content)

    assert data == {"categories": {"Foo": [foo], "Bar": [bar]}, "drops": [foo, bar]}


def test_non_ascii_dashboard_credentials_authenticate():
    server = AnalyticsServer(username="user", password="pässwörd")
    client = server.app.test_client()

    def basic(password):
        token = base64.b64encode(f"user:{password}".encode("utf-8")).decode()
        return {"Authorization": f"Basic {token}"}

    page = server.app.static_url_path + "/charts.html"

    assert client.get(page, headers=basic("pässwörd")).status_code == 200
    assert client.get(page, headers=basic("wrong")).status_code == 401
    assert client.get(page, headers=basic("pässwort")).status_code == 401


@pytest.mark.parametrize("host_header", ["evil.example", "evil.example:5000"])
def test_loopback_dashboard_rejects_foreign_host_header(host_header):
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get(
        "/streamers", base_url=f"http://{host_header}"
    )

    assert response.status_code == 403
    assert response.get_json()["error"].startswith("Unrecognized Host header.")


def test_loopback_dashboard_with_password_accepts_other_host_names():
    # Behind a reverse proxy that keeps the original Host. DNS rebinding gains
    # nothing here, because the rebound page can't supply the password.
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()

    response = client.get(
        server.app.static_url_path + "/style.css",
        base_url="http://miner.example:443",
    )
    response.close()

    assert response.status_code == 200


@pytest.mark.parametrize(
    "base_url", ["http://localhost:5000", "http://127.0.0.1:5000", "http://[::1]:5000"]
)
def test_loopback_dashboard_accepts_loopback_host_headers(
    base_url, monkeypatch, tmp_path
):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().get("/streamers", base_url=base_url)

    assert response.status_code == 200


def test_exposed_dashboard_does_not_apply_host_check():
    server = AnalyticsServer(host="0.0.0.0", username="user", password="secret")
    client = server.app.test_client()

    response = client.get(
        server.app.static_url_path + "/style.css",
        base_url="http://dashboard.example:5000",
    )
    response.close()

    assert response.status_code == 200


def test_cross_site_post_with_foreign_origin_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={"Origin": "https://evil.example"},
    )

    assert response.status_code == 403
    assert response.get_json() == {"error": "Cross-site request rejected."}


def test_cross_site_post_with_null_origin_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={"Origin": "null"},
    )

    assert response.status_code == 403


def test_same_origin_post_passes_cross_site_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={"Origin": "http://localhost"},
    )

    assert response.status_code == 200


def test_post_through_host_rewriting_proxy_passes_cross_site_guard(
    monkeypatch, tmp_path
):
    # nginx's default rewrites Host to the upstream address and passes the
    # browser's host in X-Forwarded-Host.
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    same_site = client.post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={
            "Origin": "https://miner.example",
            "X-Forwarded-Host": "miner.example",
        },
    )
    cross_site = client.post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "miner.example",
        },
    )

    assert same_site.status_code == 200
    assert cross_site.status_code == 403


def test_post_with_cross_site_fetch_metadata_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post(
        "/dashboard_prefs",
        json={"key": "dark-mode", "value": "false"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )

    assert response.status_code == 403


def test_post_without_origin_headers_passes_cross_site_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    server = AnalyticsServer(password=None)

    response = server.app.test_client().post(
        "/dashboard_prefs", json={"key": "dark-mode", "value": "false"}
    )

    assert response.status_code == 200


def test_json_endpoint_rejects_path_traversal_outside_analytics_path(
    monkeypatch, tmp_path
):
    analytics = tmp_path / "analytics"
    analytics.mkdir()
    (analytics / "example.json").write_text(
        '{"series": [{"x": 10, "y": 100}]}', encoding="utf-8"
    )
    (tmp_path / "secret.json").write_text(
        '{"series": [{"x": 10, "y": 999}]}', encoding="utf-8"
    )
    monkeypatch.setattr(Settings, "analytics_path", str(analytics), raising=False)
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    traversal = client.get("/json/..%5Csecret")
    real = client.get("/json/example")

    assert traversal.status_code == 404
    assert real.status_code == 200


def test_run_reports_port_conflict_as_another_program(monkeypatch, caplog):
    import waitress.server

    def fail_bind(*_args, **_kwargs):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(waitress.server, "create_server", fail_bind)
    server = AnalyticsServer(password=None)

    with caplog.at_level(logging.ERROR):
        server.run()

    assert "Another program" in caplog.text


def test_run_reports_other_bind_failures_without_blaming_another_program(
    monkeypatch, caplog
):
    import waitress.server

    def fail_bind(*_args, **_kwargs):
        raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")

    monkeypatch.setattr(waitress.server, "create_server", fail_bind)
    server = AnalyticsServer(password=None)

    with caplog.at_level(logging.ERROR):
        server.run()

    assert "Could not start the analytics dashboard" in caplog.text
    assert "Check 'host' and 'port'" in caplog.text
    assert "Another program" not in caplog.text


def test_log_endpoint_serves_configured_log_file(tmp_path):
    log_file = tmp_path / "someone.20260101-120000.log"
    log_file.write_bytes(b"line one\nline two\n")
    server = AnalyticsServer(password=None, logs_file=str(log_file))

    response = server.app.test_client().get("/log?lastIndex=0")

    assert response.status_code == 200
    assert response.get_data() == b"line one\nline two\n"
    assert response.headers["X-Log-Position"] == str(log_file.stat().st_size)


def test_log_endpoint_reports_missing_log_file(tmp_path):
    server = AnalyticsServer(password=None, logs_file=str(tmp_path / "missing.log"))

    response = server.app.test_client().get("/log?lastIndex=0")

    assert response.status_code == 404
    assert response.get_data(as_text=True) == "Log file not found."
    assert "X-Log-Unavailable" not in response.headers


def test_log_endpoint_reports_disabled_file_logging():
    server = AnalyticsServer(password=None, logs_file=None)

    response = server.app.test_client().get("/log?lastIndex=0")

    assert response.status_code == 404
    assert response.headers["X-Log-Unavailable"] == "disabled"
    assert "File logging is disabled" in response.get_data(as_text=True)


def test_miner_passes_its_log_file_to_the_dashboard(monkeypatch):
    from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
        TwitchChannelPointsMiner,
    )
    from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
    from TwitchChannelPointsMiner.classes.Settings import Settings

    created = []

    class FakeServer:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(server_module, "AnalyticsServer", FakeServer)
    # analytics() also starts History, which would write a database.
    monkeypatch.setattr(
        "TwitchChannelPointsMiner.history.start_history", lambda *a, **k: None
    )
    monkeypatch.setattr(Settings, "enable_analytics", True, raising=False)
    miner = object.__new__(TwitchChannelPointsMiner)
    miner.username = "someone"
    miner.logs_file = "/logs/someone.20260101-120000.log"

    miner.analytics()

    assert created[0]["logs_file"] == "/logs/someone.20260101-120000.log"


def test_analytics_delete_keeps_the_file_when_history_cannot_be_cleared(
    monkeypatch, tmp_path
):
    import TwitchChannelPointsMiner.history as history_module
    from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
    from TwitchChannelPointsMiner.classes.Settings import Settings

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "alice.json").write_text("{}", encoding="utf-8")

    def locked(streamer, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(history_module, "delete_streamer_history", locked)
    response = server_module.delete_streamer_analytics("alice")

    assert response.status_code == 503
    assert (tmp_path / "alice.json").exists()

    deleted = []
    monkeypatch.setattr(
        history_module,
        "delete_streamer_history",
        lambda streamer, remove_source=None, **kwargs: (
            deleted.append(streamer),
            remove_source(),
        ),
    )
    response = server_module.delete_streamer_analytics("alice")

    assert response.status_code == 204
    assert deleted == ["alice"]
    assert not (tmp_path / "alice.json").exists()


def test_analytics_delete_clears_history_written_before_it(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
    from TwitchChannelPointsMiner.classes.Settings import Settings
    from TwitchChannelPointsMiner.history.importer import JournalImporter
    from TwitchChannelPointsMiner.history.journal import Journal
    from TwitchChannelPointsMiner.history.store import HistoryStore

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "alice.json").write_text("{}", encoding="utf-8")
    journal = Journal()
    journal.start(str(tmp_path / "history"))
    alice = SimpleNamespace(
        username="alice",
        explicitly_configured=True,
        stream=SimpleNamespace(broadcast_id="b1"),
    )
    journal.record_spend(alice, "goal", 100, "goal:1")
    journal.stop()
    store = HistoryStore(str(tmp_path / "history.sqlite3"))
    store.initialize()

    response = server_module.delete_streamer_analytics("alice")

    assert response.status_code == 204
    assert not (tmp_path / "alice.json").exists()
    # The spend was journalled before the delete but not imported yet.
    JournalImporter(store, str(tmp_path / "history")).poll()
    assert store.streamers(days=3650) == []


def test_analytics_delete_keeps_the_file_when_history_cannot_load(
    monkeypatch, tmp_path
):
    import sys

    from TwitchChannelPointsMiner.classes import AnalyticsServer as server_module
    from TwitchChannelPointsMiner.classes.Settings import Settings

    monkeypatch.setattr(Settings, "analytics_path", str(tmp_path), raising=False)
    (tmp_path / "alice.json").write_text("{}", encoding="utf-8")
    (tmp_path / "history.sqlite3").write_bytes(b"")
    # The History package cannot be imported (for example, no sqlite3).
    monkeypatch.setitem(sys.modules, "TwitchChannelPointsMiner.history", None)

    response = server_module.delete_streamer_analytics("alice")

    assert response.status_code == 503
    assert (tmp_path / "alice.json").exists()

    (tmp_path / "history.sqlite3").unlink()
    response = server_module.delete_streamer_analytics("alice")
    assert response.status_code == 204
    assert not (tmp_path / "alice.json").exists()
