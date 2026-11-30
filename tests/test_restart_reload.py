import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from TwitchChannelPointsMiner.classes.AnalyticsServer import (
    MINER_INSTANCE_HEADER,
    AnalyticsServer,
)
from TwitchChannelPointsMiner.classes.Settings import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_every_response_names_the_server_process():
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    asset = client.head("/assets/style.css")
    refused = client.post("/config/restart")

    assert asset.status_code == 200
    assert asset.headers[MINER_INSTANCE_HEADER] == server.instance_id
    assert refused.headers[MINER_INSTANCE_HEADER] == server.instance_id


def test_each_server_process_gets_its_own_instance_id():
    first = AnalyticsServer(password=None)
    second = AnalyticsServer(password=None)

    assert first.instance_id != second.instance_id


def test_dashboard_page_embeds_the_instance_that_served_it(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    server = AnalyticsServer(password=None)

    page = server.app.test_client().get("/").get_data(as_text=True)

    assert f'var minerInstance = "{server.instance_id}";' in page


def test_dashboard_page_probes_the_instance_route(monkeypatch):
    monkeypatch.setattr(Settings, "logger", SimpleNamespace(date_format="dd/mm/yy"))
    server = AnalyticsServer(password=None)
    client = server.app.test_client()

    page = client.get("/").get_data(as_text=True)
    match = re.search(r'var minerProbeUrl = "([^"]+)";', page)

    assert match
    probe = client.get(match.group(1))
    assert probe.status_code == 200
    assert probe.headers[MINER_INSTANCE_HEADER] == server.instance_id
    assert probe.get_json() == {"miner_instance": server.instance_id}


def test_instance_route_names_the_process_in_its_body_without_authentication():
    # The body is what survives a proxy that drops the header; the route is
    # open like the assets, whose responses already carry the same ID.
    server = AnalyticsServer(username="user", password="secret")
    client = server.app.test_client()

    probe = client.get("/miner-instance?_=123")

    assert probe.status_code == 200
    assert probe.get_json() == {"miner_instance": server.instance_id}
    assert "no-store" in probe.headers["Cache-Control"]
    assert client.get("/").status_code == 401
    assert client.get("/json_all").status_code == 401


def test_instance_route_keeps_the_dns_rebinding_guard():
    server = AnalyticsServer(password=None)

    probe = server.app.test_client().get(
        "/miner-instance", headers={"Host": "attacker.example"}
    )

    assert probe.status_code == 403
    # The refusal still names the process (as its header already does), so a
    # restart that changed allowed_hosts is seen behind a header-dropping
    # proxy.
    assert probe.get_json()["miner_instance"] == server.instance_id
    assert probe.headers[MINER_INSTANCE_HEADER] == server.instance_id


def test_restart_response_names_the_process_in_its_body():
    server = AnalyticsServer(
        username="user", password="secret", on_restart=lambda: None
    )

    response = server.app.test_client().post(
        "/config/restart",
        headers={"Authorization": "Basic dXNlcjpzZWNyZXQ="},
    )

    assert response.status_code == 202
    assert response.get_json() == {"ok": True, "miner_instance": server.instance_id}


# Runs waitForMinerRestart() from script.js with a fake clock, setTimeout and
# $.ajax. The probe reads its body as text, so like jQuery the fake hands
# done() the raw body of any 2xx and gives fail() the status and responseText.
# Each scripted poll answer is one of:
#   an instance id: a 200 whose header and JSON body both name it;
#   null: a 200 with an empty body and no header;
#   {"body": id} / {"text": ..., "instance": ...}: a 200 whose JSON body names
#   "body", or whose raw body is "text" (e.g. a proxy's HTML), with a header
#   naming "instance" when given;
#   "down": connection refused; "timeout": the probe timed out;
#   {"status": ..., "instance": ..., "body": ..., "textStatus": ...}: an error
#   response, its header naming "instance" and its JSON body naming "body".
HARNESS = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
let now = 0;
const timers = [];
global.Date = { now: () => now };
global.setTimeout = (fn, ms) => timers.push({ at: now + ms, fn });
const answers = input.answers.slice();
let polls = 0;
const headers = (instance) => ({
  getResponseHeader: (name) =>
    name === "X-Miner-Instance" ? (instance || null) : null,
});
const bodyOf = (answer) =>
  answer.body ? JSON.stringify({ miner_instance: answer.body }) : (answer.text || "");
global.$ = {
  ajax(options) {
    polls += 1;
    if (options.method !== "GET" || options.dataType !== "text") {
      throw new Error("probe must GET text: " + JSON.stringify(options));
    }
    const answer = answers.length ? answers.shift() : input.rest;
    const handlers = {};
    const request = {
      done(fn) { handlers.done = fn; return request; },
      fail(fn) { handlers.fail = fn; return request; },
    };
    timers.push({ at: now, fn: () => {
      // jQuery calls fail(xhr, textStatus); a refused connection or a
      // timeout has status 0 and no readable headers.
      if (answer === "down") return handlers.fail({ status: 0 }, "error");
      if (answer === "timeout") return handlers.fail({ status: 0 }, "timeout");
      if (answer !== null && typeof answer === "object" && "status" in answer) {
        const xhr = {
          status: answer.status,
          responseText: bodyOf(answer),
          ...headers(answer.instance),
        };
        return handlers.fail(xhr, answer.textStatus || "error");
      }
      if (answer !== null && typeof answer === "object") {
        return handlers.done(bodyOf(answer), "success", headers(answer.instance));
      }
      handlers.done(
        answer === null ? "" : JSON.stringify({ miner_instance: answer }),
        "success",
        headers(answer),
      );
    }});
    return request;
  },
};
eval(input.source);
let result = null;
let givenUpAnswering = null;
waitForMinerRestart(
  input.previous,
  () => { result = "back"; },
  (answering) => { result = "gave up"; givenUpAnswering = answering; },
);
while (result === null && timers.length) {
  timers.sort((a, b) => a.at - b.at);
  const timer = timers.shift();
  now = timer.at;
  timer.fn();
}
console.log(JSON.stringify({
  result, polls, seconds: now / 1000, answering: givenUpAnswering,
}));
"""


def _wait_for_restart(previous, answers, rest="old"):
    script = (ROOT / "assets" / "script.js").read_text(encoding="utf-8")
    source = script.split("var RESTART_POLL_INTERVAL_MS", 1)[1].split(
        "function restartMiner()", 1
    )[0]
    completed = subprocess.run(
        [shutil.which("node"), "-e", HARNESS],
        input=json.dumps(
            {
                "source": "var RESTART_POLL_INTERVAL_MS" + source,
                "previous": previous,
                "answers": answers,
                "rest": rest,
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(completed.stdout)


needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="needs Node.js to run script.js"
)


@needs_node
def test_reload_waits_for_a_new_process_not_the_old_one_still_answering():
    outcome = _wait_for_restart("old", ["old", "old", "new"])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
def test_reload_ignores_a_blip_where_the_old_process_answers_again():
    outcome = _wait_for_restart("old", ["old", "down", "old", "down", "new"])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 5


@needs_node
def test_reload_waits_out_a_slow_start_instead_of_a_fixed_delay():
    # 30 s of no answer: longer than the old fixed 15 s reload.
    outcome = _wait_for_restart("old", ["old"] + ["down"] * 15 + ["new"])

    assert outcome["result"] == "back"
    assert outcome["seconds"] > 30


@needs_node
def test_without_the_header_the_server_coming_back_counts_as_the_restart():
    outcome = _wait_for_restart("old", [None, "down", None])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
def test_without_a_page_instance_the_server_coming_back_counts_as_the_restart():
    outcome = _wait_for_restart(None, ["new", "down", "new"])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
def test_reload_gives_up_after_three_minutes():
    outcome = _wait_for_restart("old", [], rest="old")

    assert outcome["result"] == "gave up"
    assert outcome["seconds"] == pytest.approx(180, abs=2)


@needs_node
def test_without_the_header_an_old_process_still_answering_is_not_a_restart():
    outcome = _wait_for_restart("old", [], rest=None)

    assert outcome["result"] == "gave up"


@needs_node
@pytest.mark.parametrize(
    "rest, answering",
    [
        # Answers that name no process: the server is up but unidentified.
        (None, True),
        ({"text": "<html>proxy page</html>"}, True),
        # The old process still answering, or no answer at all.
        # An HTTP error that names no process: e.g. nginx replacing the new
        # miner's 403 (allowed_hosts changed) with its own page.
        ({"status": 500}, True),
        ({"status": 403, "text": "<html>403 Forbidden</html>"}, True),
        # The old process still answering, no answer at all, a timeout, or a
        # proxy saying the miner is gone.
        ("old", False),
        ({"body": "old"}, False),
        ({"status": 500, "instance": "old"}, False),
        ("down", False),
        ("timeout", False),
        ({"status": 502}, False),
    ],
)
def test_giving_up_says_whether_the_server_was_answering_unnamed(rest, answering):
    outcome = _wait_for_restart("old", [], rest=rest)

    assert outcome["result"] == "gave up"
    assert outcome["answering"] is answering


@needs_node
def test_giving_up_without_a_page_instance_counts_named_answers_as_unconfirmed():
    outcome = _wait_for_restart(None, [], rest="some")

    assert outcome["result"] == "gave up"
    assert outcome["answering"] is True


@needs_node
def test_without_the_header_the_body_still_tells_the_processes_apart():
    # The old process keeps answering, and a refused connection in between
    # must not make its next answer count as the new process.
    outcome = _wait_for_restart(
        "old", [{"body": "old"}, "down", {"body": "old"}, {"body": "new"}]
    )

    assert outcome["result"] == "back"
    assert outcome["polls"] == 4


@needs_node
@pytest.mark.parametrize("status", [401, 404, 500, 503])
def test_without_the_header_an_error_naming_a_process_in_its_body_is_not_down(
    status,
):
    outcome = _wait_for_restart(
        None, [{"status": status, "body": "old"}, None], rest=None
    )

    assert outcome["result"] == "gave up"


@needs_node
@pytest.mark.parametrize(
    "error",
    [
        # The new process refuses the probe (e.g. its allowed_hosts changed).
        {"status": 403, "instance": "new"},
        {"status": 403, "body": "new"},
    ],
)
def test_an_error_naming_the_new_process_is_the_restart(error):
    outcome = _wait_for_restart("old", ["old", "down", error])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
@pytest.mark.parametrize(
    "old_answer", [{"body": "old"}, {"status": 500, "body": "old"}, "old"]
)
@pytest.mark.parametrize("gone", ["down", {"status": 502}])
def test_an_answer_from_the_old_process_clears_an_earlier_sign_of_downtime(
    old_answer, gone
):
    # The old process answering again shows the earlier failure was
    # something else; a later answer that names no process is not the new one.
    unnamed = {"text": "<html>proxy page</html>"}
    outcome = _wait_for_restart("old", [gone, old_answer, unnamed], rest=unnamed)

    assert outcome["result"] == "gave up"


@needs_node
def test_after_the_old_process_answers_a_new_outage_still_counts():
    unnamed = {"text": ""}
    outcome = _wait_for_restart(
        "old", ["down", {"body": "old"}, "down", unnamed], rest=unnamed
    )

    assert outcome["result"] == "back"
    assert outcome["polls"] == 4


@needs_node
def test_the_new_process_refusing_the_host_is_seen_without_the_header():
    # A restart removed the proxy's host name from allowed_hosts: the new
    # process's 403 names it only in the body.
    refused = {"status": 403, "body": "new"}
    outcome = _wait_for_restart("old", [{"body": "old"}, "down", refused])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
@pytest.mark.parametrize("status", [200, 429, 500])
def test_a_proxys_json_naming_an_instance_of_its_own_is_not_a_process(status):
    # An RFC 9457 problem body has an "instance" member that names the
    # problem occurrence, not a miner process.
    problem = '{"type": "about:blank", "instance": "/miner-instance"}'
    answer = {"text": problem} if status == 200 else {"status": status, "text": problem}
    outcome = _wait_for_restart("old", ["old", answer], rest="old")

    assert outcome["result"] == "gave up"


@needs_node
@pytest.mark.parametrize("previous", ["old", None])
@pytest.mark.parametrize("status", [401, 403, 404])
def test_after_downtime_an_unidentified_refusal_is_the_server_back(previous, status):
    # The restarted miner refuses the probe (allowed_hosts changed) and a
    # proxy replaced its answer with an error page of its own.
    refused = {"status": status, "text": "<html>Forbidden</html>"}
    outcome = _wait_for_restart(previous, [{"text": ""}, "down", refused])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
@pytest.mark.parametrize("status", [408, 429, 500, 502])
def test_after_downtime_a_proxys_own_error_is_not_the_server_back(status):
    outcome = _wait_for_restart("old", [{"text": ""}, "down"], rest={"status": status})

    assert outcome["result"] == "gave up"


@needs_node
def test_without_downtime_an_unidentified_refusal_is_not_the_restart():
    outcome = _wait_for_restart("old", [], rest={"status": 403})

    assert outcome["result"] == "gave up"


@needs_node
def test_after_downtime_an_error_naming_a_process_is_the_server_back():
    # The page doesn't know the old process, but a miner answered again.
    outcome = _wait_for_restart(None, ["some", "down", {"status": 403, "body": "x"}])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
def test_a_body_that_is_not_json_under_the_new_header_is_the_restart():
    outcome = _wait_for_restart(
        "old", ["old", {"text": "<html>proxy page</html>", "instance": "new"}]
    )

    assert outcome["result"] == "back"
    assert outcome["polls"] == 2


@needs_node
def test_a_body_that_is_not_json_under_the_old_header_is_not_the_restart():
    outcome = _wait_for_restart(
        "old", [], rest={"text": "<html>proxy page</html>", "instance": "old"}
    )

    assert outcome["result"] == "gave up"


@needs_node
@pytest.mark.parametrize("previous", ["old", None])
@pytest.mark.parametrize("body", ["", "<html>proxy page</html>"])
@pytest.mark.parametrize("gone", ["down", {"status": 502}])
def test_without_header_or_json_body_the_server_answering_again_is_a_restart(
    previous, body, gone
):
    # A proxy that drops the header and replaces the body: the probe still
    # sees the server go away and answer again.
    unnamed = {"text": body}
    outcome = _wait_for_restart(previous, [unnamed, gone, unnamed], rest=unnamed)

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500])
def test_without_the_header_an_error_from_a_running_server_is_not_a_restart(status):
    # A transient error while the old process is still up: the next answer
    # without the header must not be taken as a new process.
    outcome = _wait_for_restart("old", [None, {"status": status}], rest=None)

    assert outcome["result"] == "gave up"


@needs_node
@pytest.mark.parametrize("status", [502, 503, 504, 520, 521, 522, 523, 524])
def test_without_the_header_a_proxy_reporting_the_upstream_gone_is_a_restart(status):
    outcome = _wait_for_restart("old", [None, {"status": status}, None])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
def test_without_the_header_a_refused_connection_is_a_restart():
    outcome = _wait_for_restart("old", [None, "down", None])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


@needs_node
@pytest.mark.parametrize("text_status", ["timeout", "abort"])
def test_without_the_header_a_timed_out_or_aborted_probe_is_not_a_restart(
    text_status,
):
    # A slow old process can time a probe out and then answer again.
    outcome = _wait_for_restart(
        "old", [None, {"status": 0, "textStatus": text_status}], rest=None
    )

    assert outcome["result"] == "gave up"


@needs_node
def test_a_timeout_while_the_server_restarts_does_not_hide_the_new_process():
    outcome = _wait_for_restart("old", ["old", "timeout", "down", "new"])

    assert outcome["result"] == "back"
    assert outcome["polls"] == 4


@needs_node
def test_an_error_carrying_the_header_came_from_a_running_miner():
    # The miner itself answered with 503 (and its header), so it never went
    # away; a later headerless answer must not be taken as the restart.
    outcome = _wait_for_restart(
        None, [{"status": 503, "instance": "old"}, None], rest=None
    )

    assert outcome["result"] == "gave up"


@needs_node
def test_after_an_error_from_the_old_process_the_new_one_is_still_recognised():
    outcome = _wait_for_restart(
        "old", [{"status": 500, "instance": "old"}, "down", "new"]
    )

    assert outcome["result"] == "back"
    assert outcome["polls"] == 3


RESTART_HARNESS = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
let now = 0;
const timers = [];
global.Date = { now: () => now };
global.setTimeout = (fn, ms) => timers.push({ at: now + ms, fn });
const answers = input.answers.slice();
let polls = 0;
let reloaded = false;
global.location = { reload() { reloaded = true; } };
global.minerInstance = "page";
global.minerProbeUrl = "/assets/style.css";
global.showConfigMessage = () => {};
global.showConfirmDialog = (options) => options.onConfirm();
const element = { prop() { return element; } };
global.$ = (selector) => element;
global.$.ajax = (options) => {
  if (options.method === "POST") {
    options.success({ ok: true, miner_instance: input.acceptedBody }, "success", {
      getResponseHeader: (name) =>
        name === "X-Miner-Instance" ? input.acceptedBy : null,
    });
    return;
  }
  polls += 1;
  const answer = answers.length ? answers.shift() : input.rest;
  const handlers = {};
  const request = {
    done(fn) { handlers.done = fn; return request; },
    fail(fn) { handlers.fail = fn; return request; },
  };
  timers.push({ at: now, fn: () => handlers.done(
    input.bodyOnly ? JSON.stringify({ miner_instance: answer }) : "",
    "success",
    { getResponseHeader: () => (input.bodyOnly ? null : answer) },
  )});
  return request;
};
eval(input.source);
restartMiner();
while (!reloaded && timers.length && now < 200000) {
  timers.sort((a, b) => a.at - b.at);
  const timer = timers.shift();
  now = timer.at;
  timer.fn();
}
console.log(JSON.stringify({ reloaded, polls }));
"""


def _restart(accepted_by, accepted_body, answers, rest, body_only=False):
    script = (ROOT / "assets" / "script.js").read_text(encoding="utf-8")
    source = (
        "var RESTART_POLL_INTERVAL_MS"
        + script.split("var RESTART_POLL_INTERVAL_MS", 1)[1].split(
            "function saveSourceSettings", 1
        )[0]
    )
    completed = subprocess.run(
        [shutil.which("node"), "-e", RESTART_HARNESS],
        input=json.dumps(
            {
                "source": source,
                "acceptedBy": accepted_by,
                "acceptedBody": accepted_body,
                "answers": answers,
                "rest": rest,
                "bodyOnly": body_only,
            }
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(completed.stdout)


@needs_node
def test_restart_waits_for_a_process_other_than_the_one_that_took_the_request():
    # The page was served by "page", but "accepted" took the restart request
    # (an earlier restart already replaced "page"): "accepted" still answering
    # is not the new process.
    outcome = _restart(
        "accepted", "accepted", ["accepted", "accepted", "next"], "accepted"
    )

    assert outcome == {"reloaded": True, "polls": 3}


@needs_node
def test_without_the_header_the_restart_response_body_names_the_old_process():
    # A proxy dropped every header: the restart response's body still says
    # "accepted" took it, so "accepted" answering is not mistaken for a new
    # process just because it differs from the page's own "page".
    outcome = _restart(
        None,
        "accepted",
        ["accepted", "accepted", "next"],
        "accepted",
        body_only=True,
    )

    assert outcome == {"reloaded": True, "polls": 3}
