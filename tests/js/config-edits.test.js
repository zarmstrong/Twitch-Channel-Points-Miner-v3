'use strict';

// The Config tab's unsaved edits (assets/config_edits.js).
// Run with: node tests/js/config-edits.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const {
  configOutcomeUnknown,
  createConfigEdits,
  createConfigRequests,
  createPendingOrders,
  editKeyOf,
  elementFields,
  fieldDrafts,
  mergeEditedOrder,
  newConfigRequestId,
  putBackElement,
  rebuildRows,
  restoreFieldDrafts,
} = require(path.join(__dirname, '..', '..', 'assets', 'config_edits.js'));

test('an edited field stays edited until a save of it succeeds', () => {
  const edits = createConfigEdits();
  edits.mark('console-log-level');
  edits.mark('streamer:alice:chat');
  assert.equal(edits.isEdited('console-log-level'), true);

  // Saving alice's row leaves the logging edit alone.
  edits.saved(edits.savePoint(['streamer:alice:chat', 'streamer:alice:points_limit']));
  assert.equal(edits.isEdited('streamer:alice:chat'), false);
  assert.equal(edits.isEdited('console-log-level'), true);
});

test('a field changed again while its save is in flight stays edited', () => {
  const edits = createConfigEdits();
  edits.mark('category-limit');
  edits.mark('category-sort');
  const point = edits.savePoint(['category-limit', 'category-sort']);
  // The user types again before the answer arrives.
  edits.mark('category-limit');
  edits.saved(point);
  assert.equal(edits.isEdited('category-limit'), true);
  assert.equal(edits.isEdited('category-sort'), false);
});

test('a failed save, or a save of no section, clears nothing', () => {
  const edits = createConfigEdits();
  edits.mark('daily-report-time');
  edits.savePoint(['daily-report-time']); // never passed to saved()
  edits.saved(null);
  assert.equal(edits.isEdited('daily-report-time'), true);
});

test('the save point copies its keys', () => {
  const edits = createConfigEdits();
  edits.mark('a');
  edits.mark('b');
  const keys = ['a'];
  const point = edits.savePoint(keys);
  keys.push('b');
  edits.saved(point);
  // Only the key the save was sent with is cleared.
  assert.deepEqual(edits.keys(), ['b']);
});

test('keep() drops edits of fields no longer on the tab', () => {
  const edits = createConfigEdits();
  edits.mark('streamer:bob:favorite');
  edits.mark('file-log-level');
  edits.keep(['file-log-level', 'streamer:alice:favorite']);
  assert.deepEqual(edits.keys(), ['file-log-level']);
});

test('forget() and empty keys', () => {
  const edits = createConfigEdits();
  edits.mark('');
  assert.deepEqual(edits.keys(), []);
  assert.equal(edits.isEdited(''), false);
  edits.mark('source-order');
  edits.forget('source-order');
  assert.equal(edits.isEdited('source-order'), false);
});

test('keys named like Object properties are tracked like any other', () => {
  const edits = createConfigEdits();
  assert.equal(edits.isEdited('constructor'), false);
  assert.equal(edits.isEdited('toString'), false);
  edits.mark('constructor');
  assert.equal(edits.isEdited('constructor'), true);
});

test('mergeEditedOrder keeps the shown order', () => {
  assert.deepEqual(
    mergeEditedOrder(['followers', 'streamers', 'categories'], ['streamers', 'categories', 'followers']),
    ['followers', 'streamers', 'categories'],
  );
});

test('mergeEditedOrder drops rows config.py no longer has and adds new ones in place', () => {
  assert.deepEqual(
    mergeEditedOrder(['badges', 'streamers', 'gone'], ['streamers', 'categories', 'badges']),
    ['badges', 'streamers', 'categories'],
  );
  assert.deepEqual(mergeEditedOrder(['b'], ['a', 'b']), ['a', 'b']);
  assert.deepEqual(mergeEditedOrder([], ['a', 'b']), ['a', 'b']);
  assert.deepEqual(mergeEditedOrder(['a', 'a', 'b'], ['a', 'b']), ['a', 'b']);
  assert.deepEqual(mergeEditedOrder(null, ['a']), ['a']);
});

// Fake /config requests: each send() waits until the test answers it.
function fakeServer() {
  const sent = [];
  return {
    sent,
    send(payload, requestId) {
      let answer;
      let refuse;
      const promise = new Promise((resolve, reject) => {
        answer = resolve;
        refuse = reject;
      });
      sent.push({ payload, requestId, answer, refuse });
      return promise;
    },
  };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

function setup() {
  const edits = createConfigEdits();
  const server = fakeServer();
  const rendered = [];
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: (config) => rendered.push(config),
  });
  return { edits, server, rendered, requests };
}

test('a save keeps the edits of other sections and clears its own', async () => {
  const { edits, server, rendered, requests } = setup();
  edits.mark('console-log-level');
  edits.mark('category-limit');
  const saving = requests.save({ action: 'update_category' }, ['category-limit', 'category-sort']);
  await settle();
  server.sent[0].answer({ version: 1 });
  assert.deepEqual(await saving, { ok: true, config: { version: 1 } });
  assert.deepEqual(rendered, [{ version: 1 }]);
  assert.equal(edits.isEdited('category-limit'), false);
  assert.equal(edits.isEdited('console-log-level'), true);
});

test('the edits are cleared before the reply is drawn', async () => {
  const edits = createConfigEdits();
  const seen = [];
  const requests = createConfigRequests({
    edits,
    send: () => Promise.resolve({}),
    render: () => seen.push(edits.isEdited('daily-report-time')),
  });
  edits.mark('daily-report-time');
  await requests.save({ action: 'update_logging' }, ['daily-report-time']);
  assert.deepEqual(seen, [false]);
});

test('a field changed while its save is in flight stays edited', async () => {
  const { edits, server, requests } = setup();
  edits.mark('file-log-level');
  const saving = requests.save({ action: 'update_logging' }, ['file-log-level']);
  edits.mark('file-log-level');
  await settle();
  server.sent[0].answer({});
  await saving;
  assert.equal(edits.isEdited('file-log-level'), true);
});

test('a failed save keeps every edit and draws nothing', async () => {
  const { edits, server, rendered, requests } = setup();
  edits.mark('android-login-enabled');
  const saving = requests.save({ action: 'update_login' }, ['android-login-enabled']);
  await settle();
  const xhr = { status: 400, responseJSON: { error: 'refused' } };
  server.sent[0].refuse(xhr);
  assert.deepEqual(await saving, { ok: false, error: xhr });
  assert.equal(edits.isEdited('android-login-enabled'), true);
  assert.deepEqual(rendered, []);
});

test('a reply that cannot be drawn still counts as saved and frees the queue', async () => {
  const edits = createConfigEdits();
  const server = fakeServer();
  const broken = new Error('row render bug');
  let calls = 0;
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: () => {
      calls += 1;
      if (calls === 1) throw broken;
    },
  });
  edits.mark('console-log-level');
  edits.mark('category-limit');
  const saving = requests.save({ action: 'update_logging' }, ['console-log-level']);
  const reload = requests.load();
  await settle();
  server.sent[0].answer({ version: 2 });
  // config.py was written, so the save worked: its edits are saved, the
  // others stay, and the render error comes with the result.
  assert.deepEqual(await saving, { ok: true, config: { version: 2 }, renderError: broken });
  assert.equal(edits.isEdited('console-log-level'), false);
  assert.equal(edits.isEdited('category-limit'), true);
  await settle();
  server.sent[1].answer({ version: 2 });
  assert.deepEqual(await reload, { ok: true, config: { version: 2 } });
});

test('a load whose reply cannot be drawn reports the error with the result', async () => {
  const edits = createConfigEdits();
  const broken = new Error('row render bug');
  const requests = createConfigRequests({
    edits,
    send: () => Promise.resolve({ version: 3 }),
    render: () => {
      throw broken;
    },
  });
  assert.deepEqual(await requests.load(), { ok: true, config: { version: 3 }, renderError: broken });
});

test('a request with no answer has an unknown outcome', () => {
  // The queue's own timeout, and jQuery's status for an aborted or
  // unreachable request.
  assert.equal(configOutcomeUnknown({ status: 0, statusText: 'timeout' }), true);
  assert.equal(configOutcomeUnknown({ status: 0, statusText: 'error' }), true);
  // The server answered: the request failed.
  assert.equal(configOutcomeUnknown({ status: 400, responseJSON: { error: 'refused' } }), false);
  assert.equal(configOutcomeUnknown({ status: 500 }), false);
  assert.equal(configOutcomeUnknown(null), false);
  assert.equal(configOutcomeUnknown(undefined), false);
});

test('a gateway error from a proxy has an unknown outcome, the miner\'s own does not', () => {
  const answer = (status, instance) => ({
    status,
    getResponseHeader: (name) => (name === 'X-Miner-Instance' ? instance : null),
  });
  [502, 503, 504].forEach((status) => {
    assert.equal(configOutcomeUnknown(answer(status, null)), true, String(status));
    assert.equal(configOutcomeUnknown({ status }), true, String(status));
    assert.equal(configOutcomeUnknown(answer(status, 'abc123')), false, String(status));
  });
  assert.equal(configOutcomeUnknown(answer(500, null)), false);
  assert.equal(configOutcomeUnknown(answer(501, null)), false);
});

test('a save whose payload function throws fails, reloads, and frees the queue', async () => {
  const { server, requests } = setup();
  const broken = new Error('cannot build');
  const saving = requests.save(() => {
    throw broken;
  }, []);
  assert.deepEqual(await saving, { ok: false, error: broken });
  await settle();
  // The failure path reloads config.py, then the queue moves on.
  assert.equal(server.sent.length, 1);
  assert.equal(server.sent[0].payload, null);
  server.sent[0].answer({ ok: 1 });
  const loading = requests.load();
  await settle();
  server.sent[1].answer({ ok: 2 });
  assert.deepEqual(await loading, { ok: true, config: { ok: 2 } });
});

test('a send that throws fails a load or a save instead of leaving it unanswered', async () => {
  const broken = new Error('send failed');
  const requests = createConfigRequests({
    edits: createConfigEdits(),
    send: () => {
      throw broken;
    },
    render: () => {},
  });
  assert.deepEqual(await requests.load(), { ok: false, error: broken });
  assert.deepEqual(await requests.save({ action: 'update_logging' }, []), { ok: false, error: broken });
});

test('a save settles even when marking its fields saved throws', async () => {
  const edits = createConfigEdits();
  const broken = new Error('saved failed');
  edits.saved = () => {
    throw broken;
  };
  const server = fakeServer();
  const requests = createConfigRequests({ edits, send: server.send, render: () => {} });
  const saving = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].answer({ ok: 1 });
  assert.deepEqual(await saving, { ok: false, error: broken });
  // The queue is free.
  const loading = requests.load();
  await settle();
  server.sent[1].answer({ ok: 2 });
  assert.deepEqual(await loading, { ok: true, config: { ok: 2 } });
});

test('a payload function is called when its request is sent', async () => {
  const { edits, server, rendered, requests } = setup();
  const loading = requests.load();
  let built = 0;
  const saving = requests.save(() => {
    built += 1;
    return { action: 'reorder_streamers', usernames: rendered.length ? rendered[0].names : [] };
  }, []);
  await settle();
  assert.equal(built, 0);
  server.sent[0].answer({ names: ['alice', 'dave'] });
  await loading;
  await settle();
  // Built from the reply drawn before it.
  assert.equal(built, 1);
  assert.deepEqual(server.sent[1].payload, { action: 'reorder_streamers', usernames: ['alice', 'dave'] });
  server.sent[1].answer({ names: ['alice', 'dave'] });
  assert.equal((await saving).ok, true);
  assert.equal(edits.keys().length, 0);
});

test('requests are sent one at a time and drawn in order', async () => {
  const { edits, server, rendered, requests } = setup();
  edits.mark('category-limit');
  edits.mark('console-log-level');
  const first = requests.save({ action: 'update_category' }, ['category-limit']);
  const second = requests.save({ action: 'update_logging' }, ['console-log-level']);
  const reload = requests.load();
  await settle();
  // The second waits for the first to be answered.
  assert.deepEqual(server.sent.map((item) => item.payload), [{ action: 'update_category' }]);
  server.sent[0].answer({ written: 1 });
  await first;
  await settle();
  assert.deepEqual(server.sent.map((item) => item.payload), [
    { action: 'update_category' },
    { action: 'update_logging' },
  ]);
  // A failed request is reported at once. It doesn't stop the ones after
  // it, but the tab is reloaded from config.py before they are sent.
  server.sent[1].refuse({ status: 500 });
  assert.equal((await second).ok, false);
  await settle();
  assert.equal(server.sent.length, 3);
  assert.equal(server.sent[2].payload, null);
  server.sent[2].answer({ written: 1, resync: true });
  await settle();
  assert.equal(server.sent.length, 4);
  assert.equal(server.sent[3].payload, null);
  server.sent[3].answer({ written: 1, reloaded: true });
  assert.deepEqual(await reload, { ok: true, config: { written: 1, reloaded: true } });
  assert.deepEqual(rendered, [{ written: 1 }, { written: 1, resync: true }, { written: 1, reloaded: true }]);
  // The failed logging save kept its edit.
  assert.equal(edits.isEdited('console-log-level'), true);
  assert.equal(edits.isEdited('category-limit'), false);
});

test('a failed save reloads config.py before the next request is built', async () => {
  const edits = createConfigEdits();
  const server = fakeServer();
  const rendered = [];
  const reloads = [];
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: (config) => rendered.push(config),
    reloaded: (result) => reloads.push(result),
  });
  // The add's answer is lost, though config.py got dave; a reorder waits
  // behind it, built from the latest drawn list.
  const adding = requests.save({ action: 'add', value: 'dave' }, []);
  const reordering = requests.save(() => ({ action: 'reorder', names: rendered[rendered.length - 1].names }), []);
  await settle();
  server.sent[0].refuse({ status: 0, statusText: 'timeout' });
  assert.equal((await adding).ok, false);
  await settle();
  assert.equal(server.sent.length, 2);
  assert.equal(server.sent[1].payload, null);
  server.sent[1].answer({ names: ['alice', 'dave'] });
  await settle();
  assert.deepEqual(reloads, [{ ok: true, config: { names: ['alice', 'dave'] } }]);
  assert.deepEqual(server.sent[2].payload, { action: 'reorder', names: ['alice', 'dave'] });
  server.sent[2].answer({ names: ['alice', 'dave'] });
  assert.equal((await reordering).ok, true);
});

test('a failed reload after a failed save is reported, and the queue moves on', async () => {
  const edits = createConfigEdits();
  const server = fakeServer();
  const reloads = [];
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: () => {},
    reloaded: (result) => reloads.push(result),
  });
  const saving = requests.save({ action: 'update_logging' }, []);
  const loading = requests.load();
  await settle();
  server.sent[0].refuse({ status: 500 });
  await saving;
  await settle();
  server.sent[1].refuse({ status: 0 });
  await settle();
  assert.deepEqual(reloads, [{ ok: false, error: { status: 0 } }]);
  server.sent[2].answer({ ok: 1 });
  assert.deepEqual(await loading, { ok: true, config: { ok: 1 } });
});

test('a load that fails draws nothing', async () => {
  const { server, rendered, requests } = setup();
  const loading = requests.load();
  await settle();
  server.sent[0].refuse({ status: 0 });
  assert.deepEqual(await loading, { ok: false, error: { status: 0 } });
  assert.deepEqual(rendered, []);
});

test('the save point is taken when the save is made, not when it is sent', async () => {
  const { edits, server, requests } = setup();
  const first = requests.load();
  edits.mark('update-check-enabled');
  const saving = requests.save({ action: 'update_updates' }, ['update-check-enabled']);
  // Changed again while the save waits behind the load.
  edits.mark('update-check-enabled');
  await settle();
  server.sent[0].answer({});
  await first;
  await settle();
  server.sent[1].answer({});
  await saving;
  assert.equal(edits.isEdited('update-check-enabled'), true);
});

// A fake field: value is what it shows.
function fakeField(key, value, disabled = false) {
  return {
    key,
    disabled,
    value,
    read() {
      return { value: this.value };
    },
    write(draft) {
      this.value = draft.value;
    },
  };
}

test('a rebuilt row gets back only the values the user changed', () => {
  const edits = createConfigEdits();
  const before = [
    fakeField('streamer:alice:points_limit', '500'),
    fakeField('streamer:alice:chat', 'ONLINE'),
    fakeField('notification:telegram:token', 'typed-secret'),
  ];
  edits.mark('streamer:alice:points_limit');
  edits.mark('notification:telegram:token');
  const drafts = fieldDrafts(edits, before);
  assert.deepEqual(drafts, {
    'streamer:alice:points_limit': { value: '500' },
    'notification:telegram:token': { value: 'typed-secret' },
  });

  // Rebuilt from config.py's values.
  const after = [
    fakeField('streamer:alice:points_limit', ''),
    fakeField('streamer:alice:chat', 'ALWAYS'),
    fakeField('notification:telegram:token', ''),
  ];
  restoreFieldDrafts(edits, after, drafts);
  assert.deepEqual(after.map((field) => field.value), ['500', 'ALWAYS', 'typed-secret']);
  assert.equal(edits.isEdited('streamer:alice:points_limit'), true);
});

test('a field that is disabled now keeps config.py\'s value and drops its edit', () => {
  const edits = createConfigEdits();
  edits.mark('source:followers');
  const drafts = fieldDrafts(edits, [fakeField('source:followers', 'on')]);
  const after = [fakeField('source:followers', 'off', true)];
  restoreFieldDrafts(edits, after, drafts);
  assert.equal(after[0].value, 'off');
  assert.equal(edits.isEdited('source:followers'), false);
});

test('rows that are new or gone are left alone', () => {
  const edits = createConfigEdits();
  edits.mark('streamer:bob:favorite');
  const drafts = fieldDrafts(edits, [fakeField('streamer:bob:favorite', 'x')]);
  const after = [fakeField('streamer:carol:favorite', 'y')];
  restoreFieldDrafts(edits, after, drafts);
  assert.equal(after[0].value, 'y');
  assert.deepEqual(fieldDrafts(edits, []), {});
});

test('show() draws only fields the user has not changed', () => {
  const edits = createConfigEdits();
  const drawn = [];
  edits.mark('console-log-level');
  edits.show('console-log-level', () => drawn.push('console-log-level'));
  edits.show('file-log-level', () => drawn.push('file-log-level'));
  edits.show('', () => drawn.push('no key'));
  assert.deepEqual(drawn, ['file-log-level', 'no key']);
  // Once its section is saved, it is drawn again.
  edits.saved(edits.savePoint(['console-log-level']));
  edits.show('console-log-level', () => drawn.push('console-log-level'));
  assert.deepEqual(drawn, ['file-log-level', 'no key', 'console-log-level']);
});

// Timers the test fires by hand.
function fakeTimers() {
  const timers = new Map();
  let next = 1;
  return {
    timers,
    setTimeout(callback, ms) {
      const id = next++;
      timers.set(id, { callback, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    fire() {
      const pending = [...timers.entries()];
      timers.clear();
      pending.forEach(([, timer]) => timer.callback());
    },
  };
}

test('a request that never answers times out, is aborted, and frees the queue', async () => {
  const edits = createConfigEdits();
  const clock = fakeTimers();
  const sent = [];
  const rendered = [];
  const requests = createConfigRequests({
    edits,
    timeoutMs: 60000,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    send(payload) {
      if (payload && payload.action === 'stuck') {
        const request = new Promise(() => {});
        request.abort = () => sent.push('aborted');
        sent.push('stuck');
        return request;
      }
      sent.push(payload === null ? 'load' : payload.action);
      return Promise.resolve({ from: 'server' });
    },
    render: (config) => rendered.push(config),
  });
  edits.mark('category-limit');
  const stuck = requests.save({ action: 'stuck' }, ['category-limit']);
  const reload = requests.load();
  await settle();
  assert.deepEqual(sent, ['stuck']);
  assert.equal([...clock.timers.values()][0].ms, 60000);
  clock.fire();
  const result = await stuck;
  assert.equal(result.ok, false);
  assert.equal(result.error.statusText, 'timeout');
  // The edit is kept, and the next request goes out.
  assert.equal(edits.isEdited('category-limit'), true);
  assert.deepEqual(await reload, { ok: true, config: { from: 'server' } });
  // Reloaded after the failure, then the load that was waiting.
  assert.deepEqual(sent, ['stuck', 'aborted', 'load', 'load']);
  assert.deepEqual(rendered, [{ from: 'server' }, { from: 'server' }]);
  // An answered request stops its timer.
  assert.equal(clock.timers.size, 0);
});

// A server whose requests record the request id they were sent with.
function setupWithIds() {
  const edits = createConfigEdits();
  const server = fakeServer();
  const rendered = [];
  const reloads = [];
  let counter = 0;
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: (config) => rendered.push(config),
    reloaded: (result) => reloads.push(result),
    requestId: () => `request-${++counter}`,
  });
  return { edits, server, rendered, reloads, requests };
}

test('each save is sent with a new request id, and a load with none', async () => {
  const { server, requests } = setupWithIds();
  const loading = requests.load();
  const first = requests.save({ action: 'update_logging' }, []);
  const second = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].answer({ ok: 0 });
  await loading;
  await settle();
  server.sent[1].answer({ ok: 1 });
  await first;
  await settle();
  server.sent[2].answer({ ok: 2 });
  await second;
  assert.deepEqual(server.sent.map((item) => item.requestId), [null, 'request-1', 'request-2']);
});

test('a save with no answer reloads straight away, naming its request id', async () => {
  const { server, requests } = setupWithIds();
  const saving = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].refuse({ status: 0, statusText: 'timeout' });
  assert.equal((await saving).ok, false);
  await settle();
  assert.equal(server.sent.length, 2);
  assert.equal(server.sent[1].payload, null);
  assert.equal(server.sent[1].requestId, 'request-1');
});

test('a refused save reloads without a request id', async () => {
  const { server, requests } = setupWithIds();
  const saving = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].refuse({ status: 400 });
  await saving;
  await settle();
  assert.equal(server.sent[1].payload, null);
  assert.equal(server.sent[1].requestId, null);
});

test('a retry after a lost save is sent with a new request id', async () => {
  const { server, requests } = setupWithIds();
  const saving = requests.save({ action: 'add', value: 'dave' }, []);
  const retry = requests.save({ action: 'add', value: 'dave' }, []);
  await settle();
  server.sent[0].refuse({ status: 0 });
  await saving;
  await settle();
  server.sent[1].answer({ request: { id: 'request-1', status: 'cancelled', error: null } });
  await settle();
  assert.equal(server.sent[2].requestId, 'request-2');
  server.sent[2].answer({ ok: 1 });
  assert.equal((await retry).ok, true);
});

test('a lost save the reload reports applied counts as saved', async () => {
  const { edits, server, rendered, reloads, requests } = setupWithIds();
  edits.mark('console-log-level');
  edits.mark('category-limit');
  const saving = requests.save({ action: 'update_logging' }, ['console-log-level']);
  await settle();
  server.sent[0].refuse({ status: 0 });
  await saving;
  await settle();
  const outcome = { id: 'request-1', status: 'applied', error: null };
  server.sent[1].answer({ version: 2, request: outcome });
  await settle();
  // The outcome goes with the result, not to the tab.
  assert.deepEqual(rendered, [{ version: 2 }]);
  assert.deepEqual(reloads, [{ ok: true, config: { version: 2 }, request: outcome }]);
  assert.equal(edits.isEdited('console-log-level'), false);
  assert.equal(edits.isEdited('category-limit'), true);
});

for (const status of ['cancelled', 'refused', 'failed', 'unknown']) {
  test(`a lost save the reload reports ${status} keeps its edits`, async () => {
    const { edits, server, reloads, requests } = setupWithIds();
    edits.mark('console-log-level');
    const saving = requests.save({ action: 'update_logging' }, ['console-log-level']);
    await settle();
    server.sent[0].refuse({ status: 0 });
    await saving;
    await settle();
    const outcome = { id: 'request-1', status, error: status === 'refused' ? 'No.' : null };
    server.sent[1].answer({ version: 1, request: outcome });
    await settle();
    assert.deepEqual(reloads, [{ ok: true, config: { version: 1 }, request: outcome }]);
    assert.equal(edits.isEdited('console-log-level'), true);
  });
}

test('an outcome for another request id is not taken as this save\'s', async () => {
  const { edits, server, reloads, requests } = setupWithIds();
  edits.mark('console-log-level');
  const saving = requests.save({ action: 'update_logging' }, ['console-log-level']);
  await settle();
  server.sent[0].refuse({ status: 0 });
  await saving;
  await settle();
  server.sent[1].answer({ version: 1 });
  await settle();
  assert.deepEqual(reloads, [{ ok: true, config: { version: 1 } }]);
  assert.equal(edits.isEdited('console-log-level'), true);
});

test('a reload that throws after a lost save is still reported, as a failure', async () => {
  const { edits, server, reloads, requests } = setupWithIds();
  const broken = new Error('cannot mark saved');
  edits.saved = () => {
    throw broken;
  };
  const saving = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].refuse({ status: 0 });
  assert.equal((await saving).ok, false);
  await settle();
  server.sent[1].answer({ version: 2, request: { id: 'request-1', status: 'applied', error: null } });
  await settle();
  // The Configure dialog waits for this report: it must come.
  assert.deepEqual(reloads, [{ ok: false, error: broken }]);
  assert.equal(requests.pending(), false);
});

test('a save reports its reload to its own reloaded() when given one', async () => {
  const { server, reloads, requests } = setupWithIds();
  const own = [];
  const saving = requests.save({ action: 'update_logging' }, [], { reloaded: (result) => own.push(result) });
  await settle();
  server.sent[0].refuse({ status: 500 });
  await saving;
  await settle();
  server.sent[1].answer({ ok: 1 });
  await settle();
  assert.deepEqual(own, [{ ok: true, config: { ok: 1 } }]);
  assert.deepEqual(reloads, []);
});

test('a reload report comes with the failed save\'s own error', async () => {
  const edits = createConfigEdits();
  const server = fakeServer();
  const reports = [];
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: () => {},
    reloaded: (result, error) => reports.push({ result, error }),
    requestId: () => 'request-1',
  });
  const own = [];
  const lost = requests.save({ action: 'update_logging' }, [], {
    reloaded: (result, error) => own.push({ result, error }),
  });
  const refused = requests.save({ action: 'update_logging' }, []);
  await settle();
  server.sent[0].refuse({ status: 0 });
  await lost;
  await settle();
  // A failed reload is reported with the save's error, not the reload's.
  server.sent[1].refuse({ status: 500 });
  await settle();
  assert.deepEqual(own, [{ result: { ok: false, error: { status: 500 } }, error: { status: 0 } }]);
  server.sent[2].refuse({ status: 400 });
  await refused;
  await settle();
  server.sent[3].answer({ ok: 1 });
  await settle();
  assert.deepEqual(reports, [{ result: { ok: true, config: { ok: 1 } }, error: { status: 400 } }]);
});

test('a save whose request id cannot be made is sent without one', async () => {
  const edits = createConfigEdits();
  const server = fakeServer();
  const requests = createConfigRequests({
    edits,
    send: server.send,
    render: () => {},
    requestId: () => {
      throw new Error('no ids');
    },
  });
  const saving = requests.save({ action: 'update_logging' }, []);
  await settle();
  assert.equal(server.sent[0].requestId, null);
  server.sent[0].refuse({ status: 0 });
  await saving;
  await settle();
  assert.equal(server.sent[1].requestId, null);
});

test('new request ids are ones the miner accepts, and differ', () => {
  const ids = new Set();
  for (let i = 0; i < 50; i += 1) {
    const id = newConfigRequestId();
    assert.match(id, /^[A-Za-z0-9_-]{8,64}$/);
    ids.add(id);
  }
  assert.equal(ids.size, 50);
  // Without crypto: the Math.random() fallback.
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true, writable: true });
  try {
    assert.match(newConfigRequestId(), /^[A-Za-z0-9_-]{8,64}$/);
  } finally {
    if (saved) Object.defineProperty(globalThis, 'crypto', saved);
    else delete globalThis.crypto;
  }
});

test('without a timeout the request is used as it is', async () => {
  const edits = createConfigEdits();
  const requests = createConfigRequests({
    edits,
    send: () => Promise.resolve({ ok: 1 }),
    render: () => {},
  });
  assert.deepEqual(await requests.load(), { ok: true, config: { ok: 1 } });
});

test('pending() is false with nothing queued and true while a request is out', async () => {
  const { server, requests } = setup();
  assert.equal(requests.pending(), false);
  const saving = requests.save({ action: 'update_logging' }, []);
  // Queued, not sent yet.
  assert.equal(requests.pending(), true);
  await settle();
  assert.equal(server.sent.length, 1);
  assert.equal(requests.pending(), true);
  server.sent[0].answer({ ok: 1 });
  assert.equal((await saving).ok, true);
  await settle();
  assert.equal(requests.pending(), false);
});

test('pending() counts every queued load, save and after() job', async () => {
  const { server, requests } = setup();
  const loading = requests.load();
  const saving = requests.save({ action: 'update_logging' }, []);
  let finish;
  const waiting = requests.after(() => new Promise((resolve) => {
    finish = resolve;
  }));
  await settle();
  server.sent[0].answer({ ok: 1 });
  await loading;
  await settle();
  // The save and the after() job are still queued.
  assert.equal(requests.pending(), true);
  server.sent[1].answer({ ok: 2 });
  await saving;
  await settle();
  assert.equal(requests.pending(), true);
  finish();
  await waiting;
  await settle();
  assert.equal(requests.pending(), false);
});

test('pending() goes back to false after a failed load and an after() job that throws', async () => {
  const { server, requests } = setup();
  const loading = requests.load();
  await settle();
  server.sent[0].refuse({ status: 400 });
  assert.equal((await loading).ok, false);
  await settle();
  assert.equal(requests.pending(), false);

  const broken = new Error('job failed');
  const throwing = requests.after(() => {
    throw broken;
  });
  assert.equal(requests.pending(), true);
  await assert.rejects(throwing, broken);
  await settle();
  assert.equal(requests.pending(), false);

  const rejecting = requests.after(() => Promise.reject(broken));
  await assert.rejects(rejecting, broken);
  await settle();
  assert.equal(requests.pending(), false);
});

test('pending() goes back to false after a save whose payload function throws', async () => {
  const { server, requests } = setup();
  const saving = requests.save(() => {
    throw new Error('cannot build');
  }, []);
  assert.equal((await saving).ok, false);
  await settle();
  // The reload after the failure is still out.
  assert.equal(requests.pending(), true);
  server.sent[0].answer({ ok: 1 });
  await settle();
  assert.equal(requests.pending(), false);
});

// Just enough of a DOM element for elementFields() and putBackElement():
// attributes, an id, disabled, a value, and a parent.
class FakeElement {
  constructor(attributes = {}, value = '') {
    this.attributeMap = new Map(Object.entries(attributes));
    this.value = value;
    this.disabled = false;
    this.parentNode = null;
  }

  get id() {
    return this.attributeMap.get('id') || '';
  }

  get attributes() {
    return [...this.attributeMap].map(([name, value]) => ({ name, value }));
  }

  getAttribute(name) {
    return this.attributeMap.has(name) ? this.attributeMap.get(name) : null;
  }

  hasAttribute(name) {
    return this.attributeMap.has(name);
  }

  setAttribute(name, value) {
    this.attributeMap.set(name, String(value));
  }

  removeAttribute(name) {
    this.attributeMap.delete(name);
  }
}

class FakeParent {
  constructor(children) {
    this.children = [];
    children.forEach((child) => this.append(child));
  }

  append(child) {
    child.parentNode = this;
    this.children.push(child);
  }

  replaceChild(added, removed) {
    const index = this.children.indexOf(removed);
    assert.notEqual(index, -1);
    // Like the DOM: an element moved here leaves its old parent.
    if (added.parentNode) {
      const old = added.parentNode.children;
      old.splice(old.indexOf(added), 1);
    }
    removed.parentNode = null;
    added.parentNode = this;
    this.children[index] = added;
  }
}

// A notification card as renderNotificationSettings() draws it from config.py.
function notificationCard(tokenPlaceholder) {
  return new FakeParent([
    new FakeElement({ 'data-edit-key': 'notification:telegram:enabled', type: 'checkbox' }),
    new FakeElement({
      'data-edit-key': 'notification:telegram:token',
      type: 'password',
      placeholder: tokenPlaceholder,
    }),
    new FakeElement({ 'data-edit-key': 'notification:telegram:chat_id', type: 'number' }, '123'),
  ]);
}

test('editKeyOf() reads data-edit-key, then the id', () => {
  assert.equal(editKeyOf(new FakeElement({ 'data-edit-key': 'source:badges', id: 'x' })), 'source:badges');
  assert.equal(editKeyOf(new FakeElement({ id: 'console-log-level' })), 'console-log-level');
  assert.equal(editKeyOf(new FakeElement()), '');
  assert.equal(editKeyOf(null), '');
});

test('a rebuilt notification card gets back the typed secret element', () => {
  const edits = createConfigEdits();
  const before = notificationCard('');
  const typed = before.children[1];
  typed.value = 'typed-secret';
  edits.mark('notification:telegram:token');

  // Another section is saved: the card is rebuilt from config.py.
  const drafts = fieldDrafts(edits, elementFields(before.children));
  const after = notificationCard('Configured — leave blank to keep');
  const rebuiltChatId = after.children[2];
  restoreFieldDrafts(edits, elementFields(after.children), drafts);

  assert.equal(after.children[1], typed);
  assert.equal(after.children[1].value, 'typed-secret');
  // Its attributes are config.py's now.
  assert.equal(typed.getAttribute('placeholder'), 'Configured — leave blank to keep');
  assert.equal(typed.parentNode, after);
  // Fields nobody edited are the rebuilt ones.
  assert.equal(after.children[2], rebuiltChatId);
  assert.equal(after.children[0].parentNode, after);
});

test('putBackElement() drops attributes the rebuilt field no longer has', () => {
  const kept = new FakeElement({ 'data-edit-key': 'history-retention-days', max: '3650', title: 'old' }, '1e');
  const rebuilt = new FakeElement({ 'data-edit-key': 'history-retention-days', title: 'new' });
  const parent = new FakeParent([rebuilt]);
  putBackElement(kept, rebuilt);
  assert.deepEqual(parent.children, [kept]);
  assert.equal(kept.value, '1e');
  assert.deepEqual(kept.attributes, [
    { name: 'data-edit-key', value: 'history-retention-days' },
    { name: 'title', value: 'new' },
  ]);
  assert.equal(rebuilt.parentNode, null);
});

test('a rebuilt field that is disabled now is not replaced', () => {
  const edits = createConfigEdits();
  const before = new FakeParent([new FakeElement({ 'data-edit-key': 'source:followers' })]);
  edits.mark('source:followers');
  const drafts = fieldDrafts(edits, elementFields(before.children));
  const locked = new FakeElement({ 'data-edit-key': 'source:followers' });
  locked.disabled = true;
  const after = new FakeParent([locked]);
  restoreFieldDrafts(edits, elementFields(after.children), drafts);
  assert.deepEqual(after.children, [locked]);
  assert.equal(edits.isEdited('source:followers'), false);
});

test('two rebuilt fields with one key get the draft once', () => {
  const edits = createConfigEdits();
  const typed = new FakeElement({ 'data-edit-key': 'streamer:alice:points_limit' }, '500');
  const other = new FakeElement({ 'data-edit-key': 'streamer:alice:points_limit' }, '');
  new FakeParent([typed, other]);
  edits.mark('streamer:alice:points_limit');
  // The first field with the key is the one kept.
  const drafts = fieldDrafts(edits, elementFields([typed, other]));
  assert.equal(drafts['streamer:alice:points_limit'].element, typed);

  const first = new FakeElement({ 'data-edit-key': 'streamer:alice:points_limit' });
  const second = new FakeElement({ 'data-edit-key': 'streamer:alice:points_limit' });
  const rowOne = new FakeParent([first]);
  const rowTwo = new FakeParent([second]);
  restoreFieldDrafts(edits, elementFields([first, second]), drafts);
  // Each row still has its field.
  assert.deepEqual(rowOne.children, [typed]);
  assert.deepEqual(rowTwo.children, [second]);
  assert.equal(typed.value, '500');
});

test('a pending order is drawn until its own request finishes', () => {
  const orders = createPendingOrders();
  const configured = ['alice', 'bob', 'carol'];
  assert.deepEqual(orders.arrange('streamers', configured, (name) => name), configured);
  const first = orders.start('streamers', ['bob', 'carol', 'alice']);
  // Another reply, from config.py's old order, and one that added dave.
  assert.deepEqual(orders.arrange('streamers', configured, (name) => name), ['bob', 'carol', 'alice']);
  assert.deepEqual(orders.arrange('streamers', ['alice', 'dave', 'bob', 'carol'], (name) => name), ['bob', 'carol', 'alice', 'dave']);
  // Other lists aren't affected.
  assert.deepEqual(orders.arrange('categories', ['x', 'y'], (name) => name), ['x', 'y']);
  // Dragged again before the first request finished: the first one's finish
  // leaves the second order.
  const second = orders.start('streamers', ['carol', 'bob', 'alice']);
  orders.finish('streamers', first);
  assert.deepEqual(orders.arrange('streamers', configured, (name) => name), ['carol', 'bob', 'alice']);
  orders.finish('streamers', second);
  assert.deepEqual(orders.arrange('streamers', configured, (name) => name), configured);
});

test('a pending order places a repeated name by its occurrence', () => {
  const orders = createPendingOrders();
  const items = [{ name: 'Chess', id: 1 }, { name: 'Art', id: 2 }, { name: 'Chess', id: 3 }];
  orders.start('categories', ['Art', 'Chess', 'Chess']);
  assert.deepEqual(orders.arrange('categories', items, (item) => item.name).map((item) => item.id), [2, 1, 3]);
  orders.start('categories', ['Chess', 'Chess', 'Art']);
  assert.deepEqual(orders.arrange('categories', items, (item) => item.name).map((item) => item.id), [1, 3, 2]);
  // config.py has one Chess now: the second one is gone.
  assert.deepEqual(orders.arrange('categories', [{ name: 'Chess', id: 1 }, { name: 'Art', id: 2 }], (item) => item.name)
    .map((item) => item.id), [1, 2]);
});

test('a pending order without nameOf matches the items themselves', () => {
  const orders = createPendingOrders();
  orders.start('categories', ['Art', 'Chess', 'Chess', 'Music']);
  // config.py's list, with Music gone and Go added after its first Chess.
  assert.deepEqual(orders.arrange('categories', ['Chess', 'Go', 'Art', 'Chess']), ['Art', 'Chess', 'Go', 'Chess']);
  // A nameOf that isn't a function is left out too.
  assert.deepEqual(orders.arrange('categories', ['Chess', 'Art'], null), ['Art', 'Chess']);
  // With nameOf, items are matched by their names, as before.
  const items = [{ name: 'Chess', id: 1 }, { name: 'Art', id: 2 }];
  assert.deepEqual(orders.arrange('categories', items, (item) => item.name).map((item) => item.id), [2, 1]);
});

// rebuildRows()'s view of a FakeParent whose children are the fields, the
// way rebuildConfigRows() in script.js works on a jQuery container.
function fakeRows(parent) {
  const log = [];
  return {
    log,
    fields: () => elementFields(parent.children),
    detach() {
      const old = parent.children;
      parent.children = [];
      old.forEach((child) => {
        child.parentNode = null;
      });
      return old;
    },
    putBack(old) {
      log.push('putBack');
      parent.children.forEach((child) => {
        child.parentNode = null;
      });
      parent.children = [];
      old.forEach((child) => parent.append(child));
    },
    discard(old) {
      log.push(['discard', old.length]);
    },
  };
}

test('rebuildRows() gives the rebuilt rows the user\'s typed fields', () => {
  const edits = createConfigEdits();
  const parent = notificationCard('');
  const typed = parent.children[1];
  typed.value = 'typed-secret';
  edits.mark('notification:telegram:token');
  const rows = fakeRows(parent);
  let seen = null;

  rebuildRows(edits, rows, (drafts) => {
    seen = Object.keys(drafts);
    // The user's element is still in the old rows while they are rebuilt.
    assert.equal(drafts['notification:telegram:token'].element, typed);
    notificationCard('Configured — leave blank to keep').children.slice().forEach((child) => parent.append(child));
  });

  assert.deepEqual(seen, ['notification:telegram:token']);
  assert.equal(parent.children.length, 3);
  assert.equal(parent.children[1], typed);
  assert.equal(typed.value, 'typed-secret');
  assert.equal(typed.parentNode, parent);
  assert.equal(typed.getAttribute('placeholder'), 'Configured — leave blank to keep');
  assert.deepEqual(rows.log, [['discard', 3]]);
  assert.equal(edits.isEdited('notification:telegram:token'), true);
});

test('rebuildRows() puts the old rows back when the rebuild throws', () => {
  const edits = createConfigEdits();
  const parent = notificationCard('');
  const before = parent.children.slice();
  const typed = before[1];
  typed.value = 'typed-secret';
  edits.mark('notification:telegram:token');
  const rows = fakeRows(parent);
  const broken = new Error('row render bug');

  assert.throws(() => rebuildRows(edits, rows, () => {
    // Half drawn, then a bug.
    parent.append(new FakeElement({ 'data-edit-key': 'notification:telegram:enabled' }));
    throw broken;
  }), broken);

  // The rows are as they were, with what the user typed, and still edited.
  assert.deepEqual(parent.children, before);
  assert.equal(typed.parentNode, parent);
  assert.equal(typed.value, 'typed-secret');
  assert.deepEqual(rows.log, ['putBack']);
  assert.equal(edits.isEdited('notification:telegram:token'), true);
});
