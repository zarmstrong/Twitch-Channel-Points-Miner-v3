'use strict';

// The History tab's refresh flow (refreshHistory() in assets/history.js)
// with the Streamers box listing every streamer: a failed
// GET /history/streamers/all is shown in that box alone, the list is reused
// by timed refreshes for ALL_STREAMERS_MAX_AGE_MS, and a batch that is given
// up or replaced renders nothing and caches nothing (#397); an open
// drill-down shows the streaks its own request returns.  The script is
// loaded into a fake page with node:vm and drives fake requests and timers.
// Run with: node tests/js/history-refresh.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const historyPath = path.join(__dirname, '..', '..', 'assets', 'history.js');
const source = fs.readFileSync(historyPath, 'utf8');
const { ALL_STREAMERS_MAX_AGE_MS, REQUEST_TIMEOUT_MS } = require(historyPath);

// What each of the batch's requests answers by default.  streamers/all lists
// 'erin', who is outside the window and so only in that list.
const BODIES = {
  overview: {
    window: { points_gained: 1200 },
    today: {},
    lifetime: {},
    current_run: null,
    active_watch_sessions: 0,
    live_streams: 0,
  },
  streamers: { streamers: [{ streamer: 'alice', points_gained: 1200 }] },
  daily: { daily: [] },
  sessions: { sessions: [], kind: 'watch', total: 0 },
  events: { events: [{ type: 'points', streamer: 'alice', label: '+1200', ts: 100 }] },
  activity: {},
  games: { games: [] },
  drops: { drops: [] },
  'streamers/all': { streamers: [{ streamer: 'erin', last_seen: 50 }] },
};

const BATCH = Object.keys(BODIES);
const WINDOW_BATCH = BATCH.filter((name) => name !== 'streamers/all');
const PANELS = [
  'history-cards',
  'history-activity',
  'history-games',
  'history-drops',
  'history-streamers',
  'history-sessions',
  'history-events',
];

function stubElement(id) {
  return {
    id,
    innerHTML: '',
    textContent: '',
    value: '',
    options: [],
    style: { display: '' },
    classList: { toggle() {} },
    addEventListener() {},
    appendChild() {},
    removeChild() {},
    scrollIntoView() {},
  };
}

// Loads assets/history.js into a new fake page.
function loadPage() {
  const elements = new Map();
  const windowListeners = {};
  const requests = [];
  const timers = [];
  const clock = { now: 1_000_000 };

  class FakeDate extends Date {
    static now() {
      return clock.now;
    }
  }

  const page = {
    hooks: {},
    requests,
    timers,
    clock,
    windowListeners,
    element(id) {
      if (!elements.has(id)) elements.set(id, stubElement(id));
      return elements.get(id);
    },
  };

  const window = {
    __historyTestHooks: page.hooks,
    location: { search: '', hash: '' },
    addEventListener(type, listener) {
      windowListeners[type] = listener;
    },
  };
  const document = {
    visibilityState: 'visible',
    getElementById: (id) => page.element(id),
    createElement: (tag) => stubElement(tag),
    addEventListener() {},
  };
  // Each call is answered by the test (respond/fail); like a request whose
  // answer arrives as it is aborted, an abort alone doesn't settle it.
  function fetch(url, init) {
    return new Promise((resolve, reject) => {
      requests.push({
        url,
        path: url.split('?')[0].replace(/^\/history\//, ''),
        signal: init.signal,
        resolve,
        reject,
      });
    });
  }
  function addTimer(fn, ms, repeat) {
    const timer = { id: timers.length + 1, fn, ms, repeat, cleared: false };
    timers.push(timer);
    return timer.id;
  }
  function clearTimer(id) {
    const timer = timers.find((item) => item.id === id);
    if (timer) timer.cleared = true;
  }

  const context = vm.createContext({
    window,
    document,
    fetch,
    AbortController,
    URLSearchParams,
    Date: FakeDate,
    setTimeout: (fn, ms) => addTimer(fn, ms, false),
    clearTimeout: clearTimer,
    setInterval: (fn, ms) => addTimer(fn, ms, true),
    clearInterval: clearTimer,
  });
  vm.runInContext(source, context, { filename: historyPath });
  assert.equal(typeof page.hooks.refreshHistory, 'function');
  return page;
}

// Lets every settled request's handlers run.
function settle() {
  return new Promise((resolve) => setImmediate(resolve));
}

function respond(request, body, status = 200) {
  request.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  });
}

function abortError() {
  const error = new Error('The operation was aborted.');
  error.name = 'AbortError';
  return error;
}

// The batch's requests by path, checking it holds exactly names.
function batchOf(requests, names) {
  assert.deepEqual(requests.map((request) => request.path).sort(), names.slice().sort());
  return Object.fromEntries(requests.map((request) => [request.path, request]));
}

// The requests made since the first `from`.
function since(page, from) {
  return page.requests.slice(from);
}

async function answer(batch, bodies = {}) {
  Object.keys(batch).forEach((name) => {
    respond(batch[name], name in bodies ? bodies[name] : BODIES[name]);
  });
  await settle();
}

// Fires the pending timers of ms, as if that much time had passed.
function fireTimers(page, ms) {
  page.timers
    .filter((timer) => !timer.cleared && timer.ms === ms)
    .forEach((timer) => {
      if (!timer.repeat) timer.cleared = true;
      timer.fn();
    });
}

// A visible tab whose Streamers box lists every streamer, with every panel
// marked so a test can tell whether anything rendered into it.
function visibleAllScope() {
  const page = loadPage();
  page.hooks.state.visible = true;
  page.hooks.state.streamerScope = 'all';
  markPanels(page);
  return page;
}

function markPanels(page) {
  PANELS.forEach((id) => {
    page.element(id).innerHTML = 'before';
  });
}

function assertPanelsUnchanged(page) {
  PANELS.forEach((id) => {
    assert.equal(page.element(id).innerHTML, 'before', id);
  });
}

function streamersBox(page) {
  return page.element('history-streamers').innerHTML;
}

function errorBox(page) {
  const box = page.element('history-error');
  return { text: box.textContent, display: box.style.display };
}

test('a failed list of every streamer still renders the other panels', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  const batch = batchOf(page.requests, BATCH);

  // It fails first, so the batch must keep waiting for the others.
  respond(batch['streamers/all'], {}, 500);
  await settle();
  assertPanelsUnchanged(page);
  await answer(
    Object.fromEntries(WINDOW_BATCH.map((name) => [name, batch[name]])),
  );

  assert.match(page.element('history-cards').innerHTML, /Points gained/);
  assert.match(page.element('history-events').innerHTML, /data-history-streamer="alice"/);
  assert.deepEqual(errorBox(page), { text: '', display: 'none' });
  assert.match(page.element('history-status').textContent, /^Updated /);
  const box = streamersBox(page);
  assert.match(box, /data-history-streamers-scope="window">show this window only</);
  assert.match(box, /Could not load every streamer: HTTP 500\. Try Refresh\./);
  assert.doesNotMatch(box, /alice/);
  assert.equal(page.hooks.state.allStreamers, null);
  assert.equal(page.hooks.state.request, null);
});

test('timed refreshes reuse the list of every streamer until it is old', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  let batch = batchOf(page.requests, BATCH);
  respond(batch['streamers/all'], {}, 500);
  await answer(Object.fromEntries(WINDOW_BATCH.map((name) => [name, batch[name]])));
  assert.equal(page.hooks.state.allStreamers, null);

  // The failed list isn't cached: the next timed refresh reads it again.
  let from = page.requests.length;
  page.hooks.refreshHistory();
  batch = batchOf(since(page, from), BATCH);
  const fetchedAt = page.clock.now;
  await answer(batch);
  assert.deepEqual(JSON.parse(JSON.stringify(page.hooks.state.allStreamers)), {
    payload: BODIES['streamers/all'],
    fetchedAt,
  });
  assert.match(streamersBox(page), /data-history-streamer="erin"/);

  // A minute later: the window's eight requests only, and the cached list.
  page.clock.now = fetchedAt + 60000;
  markPanels(page);
  from = page.requests.length;
  page.hooks.refreshHistory();
  batch = batchOf(since(page, from), WINDOW_BATCH);
  await answer(batch);
  assert.match(streamersBox(page), /data-history-streamer="erin"/);
  assert.match(page.element('history-status').textContent, /^Updated /);
  assert.equal(page.hooks.state.allStreamers.fetchedAt, fetchedAt);

  // Once it is ALL_STREAMERS_MAX_AGE_MS old, a timed refresh reads it again.
  page.clock.now = fetchedAt + ALL_STREAMERS_MAX_AGE_MS;
  from = page.requests.length;
  page.hooks.refreshHistory();
  batch = batchOf(since(page, from), BATCH);
  await answer(batch, {
    'streamers/all': { streamers: [{ streamer: 'frank', last_seen: 60 }] },
  });
  assert.equal(page.hooks.state.allStreamers.fetchedAt, page.clock.now);
  assert.match(streamersBox(page), /data-history-streamer="frank"/);
  assert.doesNotMatch(streamersBox(page), /erin/);

  // A Refresh whose list fails drops the young copy, so the next timed
  // refresh asks again instead of showing it.
  from = page.requests.length;
  page.hooks.refreshHistory(true);
  batch = batchOf(since(page, from), BATCH);
  respond(batch['streamers/all'], {}, 500);
  await answer(Object.fromEntries(WINDOW_BATCH.map((name) => [name, batch[name]])));
  assert.equal(page.hooks.state.allStreamers, null);
  from = page.requests.length;
  page.hooks.refreshHistory();
  batchOf(since(page, from), BATCH);
});

test('another failed request fails the whole refresh and caches nothing', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  const batch = batchOf(page.requests, BATCH);

  // The list of every streamer answers before the overview fails.
  respond(batch['streamers/all'], BODIES['streamers/all']);
  await settle();
  respond(batch.overview, { error: 'Overview failed' }, 500);
  await settle();

  assert.deepEqual(errorBox(page), { text: 'Overview failed', display: 'block' });
  assert.equal(page.element('history-status').textContent, '');
  assertPanelsUnchanged(page);
  assert.equal(page.hooks.state.allStreamers, null);
  // The batch's other requests are stopped.
  assert.equal(batch.streamers.signal.aborted, true);

  // Answers arriving after that change nothing.
  await answer(
    Object.fromEntries(
      WINDOW_BATCH.filter((name) => name !== 'overview').map((name) => [name, batch[name]]),
    ),
  );
  assertPanelsUnchanged(page);
  assert.equal(page.hooks.state.allStreamers, null);
});

test('a refresh that times out renders nothing, even when the list then fails', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  const batch = batchOf(page.requests, BATCH);
  // Everything but the list of every streamer answers in time.
  await answer(Object.fromEntries(WINDOW_BATCH.map((name) => [name, batch[name]])));
  assertPanelsUnchanged(page);

  fireTimers(page, REQUEST_TIMEOUT_MS);
  await settle();
  assert.equal(batch['streamers/all'].signal.aborted, true);
  assert.deepEqual(errorBox(page), {
    text: 'History did not respond in time. Try Refresh.',
    display: 'block',
  });

  // The aborted request then fails: not shown as the box's own error.
  batch['streamers/all'].reject(abortError());
  await settle();
  assertPanelsUnchanged(page);
  assert.equal(page.hooks.state.allStreamers, null);
  assert.equal(page.hooks.state.request, null);
});

test('a refresh cancelled by hiding the tab renders nothing', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  const batch = batchOf(page.requests, BATCH);
  page.hooks.hideHistory();
  assert.equal(batch['streamers/all'].signal.aborted, true);

  // The list fails with the abort, while the others' answers still arrive.
  batch['streamers/all'].reject(abortError());
  await answer(Object.fromEntries(WINDOW_BATCH.map((name) => [name, batch[name]])));
  assertPanelsUnchanged(page);
  assert.deepEqual(errorBox(page), { text: '', display: 'none' });
  assert.equal(page.hooks.state.allStreamers, null);
});

test('a replaced refresh neither renders nor caches the list', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory();
  const first = batchOf(page.requests, BATCH);
  const from = page.requests.length;
  page.hooks.refreshHistory(true);
  const second = batchOf(since(page, from), BATCH);
  assert.equal(first['streamers/all'].signal.aborted, true);
  assert.equal(second['streamers/all'].signal.aborted, false);

  // The first batch's answers arrive anyway.
  await answer(first, {
    'streamers/all': { streamers: [{ streamer: 'first', last_seen: 10 }] },
    events: { events: [{ type: 'points', streamer: 'first', label: '+1', ts: 1 }] },
  });
  assertPanelsUnchanged(page);
  assert.equal(page.hooks.state.allStreamers, null);
  assert.equal(page.element('history-status').textContent, 'Loading history…');

  await answer(second);
  assert.match(streamersBox(page), /data-history-streamer="erin"/);
  assert.doesNotMatch(streamersBox(page), /first/);
  assert.match(page.element('history-events').innerHTML, /data-history-streamer="alice"/);
  assert.deepEqual(
    page.hooks.state.allStreamers.payload.streamers.map((item) => item.streamer),
    ['erin'],
  );
  assert.match(page.element('history-status').textContent, /^Updated /);
});

test('a delete on the Points tab while History is hidden drops the cached list', async () => {
  const page = visibleAllScope();
  page.hooks.refreshHistory(true);
  await answer(batchOf(page.requests, BATCH));
  assert.notEqual(page.hooks.state.allStreamers, null);

  page.hooks.hideHistory();
  page.windowListeners['analytics-streamers-deleted']({ detail: { streamers: ['erin.json'] } });
  assert.equal(page.hooks.state.allStreamers, null);
  assert.equal(page.requests.length, BATCH.length);

  // Shown again within the minute: its (timed) refresh reads the list too.
  page.clock.now += 1000;
  page.hooks.showHistory();
  const batch = batchOf(since(page, BATCH.length), BATCH);
  await answer(batch, { 'streamers/all': { streamers: [] } });
  assert.match(streamersBox(page), /No streamer has History\./);
  assert.deepEqual(page.hooks.state.allStreamers.payload.streamers.length, 0);
});

test('a delete forgets a legacy spelling of the name as the server matches it', () => {
  // The Streamer filter keeps names as an earlier build stored them; a
  // delete of "alice" clears those rows too (clean_streamer), so the
  // filter, its option and the open drill-down go as well.
  const page = loadPage();
  const select = page.element('history-streamer');
  select.options = [{ value: '' }, { value: ' Alice ' }, { value: 'alicex' }, { value: 'bob' }];
  select.removeChild = (option) => {
    select.options = select.options.filter((item) => item !== option);
  };
  page.hooks.state.streamer = ' Alice ';
  page.hooks.state.detailStreamer = 'ALICE ';
  page.windowListeners['analytics-streamers-deleted']({ detail: { streamers: ['alice.json'] } });
  assert.equal(page.hooks.state.streamer, '');
  assert.equal(page.hooks.state.detailStreamer, '');
  assert.deepEqual(
    select.options.map((option) => option.value),
    ['', 'alicex', 'bob'],
  );
});

// The open drill-down's Streak history comes with the detail (`streaks`),
// which lists awards stored under every spelling of the name; it no longer
// asks GET /history/events, which matches one stored name (PR #481).
const DETAIL_BODY = {
  streamer: 'alice',
  days: 30,
  summary: { lifetime: {} },
  daily: [],
  watch_sessions: [],
  streams: [],
  events: [],
  streaks: [
    { type: 'watch_streak', streamer: 'alice', label: 'Watch streak 7', ts: 300 },
    { type: 'watch_streak', streamer: 'alice', label: null, ts: 200 },
  ],
  points: [],
  drops: [],
  games: [],
};

async function openDetail(body) {
  const page = visibleAllScope();
  page.hooks.state.detailStreamer = 'alice';
  page.hooks.refreshHistory(true);
  const detail = page.requests.filter((request) => request.path === 'streamer/alice');
  assert.equal(detail.length, 1);
  const others = page.requests.filter((request) => request.path !== 'streamer/alice');
  // The batch's one events request is Recent events', not a streak list.
  const batch = batchOf(others, BATCH);
  assert.doesNotMatch(batch.events.url, /type=watch_streak/);
  assert.equal(
    page.requests.filter((request) => /type=watch_streak/.test(request.url)).length,
    0,
  );
  respond(detail[0], body);
  await answer(batch);
  assert.equal(page.requests.length, BATCH.length + 1, 'no request after the detail');
  return page.element('history-detail').innerHTML;
}

test('the drill-down renders its streaks from the detail', async () => {
  const html = await openDetail(DETAIL_BODY);

  assert.match(html, /<h4 class="title is-6">Streak history<\/h4>/);
  const rows = html.split('Streak history')[1];
  assert.match(rows, /<td>Watch streak 7<\/td>[\s\S]*<td>Watch streak<\/td>/);
  assert.equal((rows.match(/<tr>/g) || []).length, 2);
  assert.doesNotMatch(html, /No streak events yet\./);
});

test('a drill-down without streaks says so', async () => {
  const html = await openDetail({ ...DETAIL_BODY, streaks: [] });
  assert.match(html, /No streak events yet\./);

  const missing = { ...DETAIL_BODY };
  delete missing.streaks;
  assert.match(await openDetail(missing), /No streak events yet\./);
});
