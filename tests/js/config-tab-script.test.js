'use strict';

// The Config tab's drawing code in assets/script.js, run in plain Node. The
// functions under test are taken from script.js's source and run in a
// vm context with a small fake of the jQuery calls they make, so the tests
// drive the production code without a browser.
// Run with: node tests/js/config-tab-script.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const assets = path.join(__dirname, '..', '..', 'assets');
const configEditsModule = require(path.join(assets, 'config_edits.js'));
const historySettingsModule = require(path.join(assets, 'history_settings.js'));
const script = fs.readFileSync(path.join(assets, 'script.js'), 'utf8');

// The source of script.js's top-level function name, up to the next one.
function scriptFunction(name) {
  const start = script.indexOf(`\nfunction ${name}(`);
  assert.notEqual(start, -1, `script.js has no function ${name}`);
  const end = script.indexOf('\nfunction ', start + 1);
  return script.slice(start, end === -1 ? undefined : end);
}

// A DOM node with just what the fake jQuery below needs.
class Node {
  constructor(tag) {
    this.tag = tag;
    this.attrs = new Map();
    this.props = {};
    this.dataMap = {};
    this.children = [];
    this.parent = null;
    this.textContent = '';
    this.value = '';
  }

  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
  }

  get id() {
    return this.getAttribute('id') || '';
  }

  get disabled() {
    return this.props.disabled === true;
  }

  descendants() {
    return this.children.flatMap((child) => [child, ...child.descendants()]);
  }

  matches(selector) {
    const match = /^(\w+)?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/.exec(selector);
    assert.ok(match, `the fake can't match ${selector}`);
    const [, tag, attr, value] = match;
    if (tag && this.tag !== tag) return false;
    if (attr && !this.attrs.has(attr)) return false;
    if (value !== undefined && this.attrs.get(attr) !== value) return false;
    return true;
  }
}

// The jQuery calls the drawing code makes, on Nodes.
function fakeJQuery(page = {}) {
  // A string appended is text.
  function nodesOf(item) {
    if (item instanceof Wrapped) return item.nodes;
    if (typeof item === 'string') {
      const text = new Node('#text');
      text.textContent = item;
      return [text];
    }
    return [item];
  }

  class Wrapped {
    constructor(nodes) {
      this.nodes = nodes;
      this.length = nodes.length;
      nodes.forEach((node, index) => {
        this[index] = node;
      });
    }

    each(callback) {
      this.nodes.forEach((node, index) => callback.call(node, index, node));
      return this;
    }

    get() {
      return this.nodes.slice();
    }

    find(selector) {
      return new Wrapped(this.nodes.flatMap((node) => node.descendants().filter((child) => child.matches(selector))));
    }

    addClass(names) {
      return this.each(function () {
        const classes = new Set((this.getAttribute('class') || '').split(' ').filter(Boolean));
        names.split(' ').forEach((name) => classes.add(name));
        this.attrs.set('class', [...classes].join(' '));
      });
    }

    toggleClass(name, on) {
      return on ? this.addClass(name) : this;
    }

    attr(name, ...value) {
      if (typeof name === 'object') {
        Object.entries(name).forEach(([key, item]) => this.attr(key, item));
        return this;
      }
      if (!value.length) {
        return this.nodes.length ? (this.nodes[0].getAttribute(name) ?? undefined) : undefined;
      }
      return this.each(function () {
        if (value[0] === null) this.attrs.delete(name);
        else this.attrs.set(name, String(value[0]));
      });
    }

    prop(name, ...set) {
      const [value] = set;
      if (!set.length) return this.nodes.length ? this.nodes[0].props[name] : undefined;
      return this.each(function () {
        this.props[name] = value;
      });
    }

    data(name, ...set) {
      const [value] = set;
      if (!set.length) return this.nodes.length ? this.nodes[0].dataMap[name] : undefined;
      return this.each(function () {
        this.dataMap[name] = value;
      });
    }

    text(...set) {
      const [value] = set;
      if (!set.length) return this.nodes.length ? this.nodes[0].textContent : '';
      return this.each(function () {
        this.textContent = String(value);
      });
    }

    html() {
      return this;
    }

    val(...set) {
      const [value] = set;
      if (!set.length) return this.nodes.length ? this.nodes[0].value : undefined;
      return this.each(function () {
        this.value = value == null ? '' : String(value);
      });
    }

    toggle() {
      return this;
    }

    append(...items) {
      const parent = this.nodes[0];
      items.forEach((item) => {
        nodesOf(item).forEach((node) => {
          node.parent = parent;
          parent.children.push(node);
        });
      });
      return this;
    }

    prepend(item) {
      const parent = this.nodes[0];
      nodesOf(item).reverse().forEach((node) => {
        node.parent = parent;
        parent.children.unshift(node);
      });
      return this;
    }
  }

  function $(arg) {
    if (arg instanceof Wrapped) return arg;
    if (arg instanceof Node) return new Wrapped([arg]);
    const tag = /^<(\w+)>$/.exec(arg);
    if (tag) return new Wrapped([new Node(tag[1])]);
    // A page element by id, created on first use.
    const id = /^#([\w-]+)$/.exec(arg);
    assert.ok(id, `the fake can't select ${arg}`);
    if (!page[id[1]]) {
      page[id[1]] = new Node('input');
      page[id[1]].attrs.set('id', id[1]);
    }
    return new Wrapped([page[id[1]]]);
  }

  return $;
}

// script.js's functions names, run in a context holding what they use.
function loadScript(names, globals = {}) {
  const page = {};
  const context = vm.createContext({
    $: fakeJQuery(page),
    configEdits: configEditsModule.createConfigEdits(),
    editKeyOf: configEditsModule.editKeyOf,
    normalizeHistorySettings: historySettingsModule.normalizeHistorySettings,
    historySettingsForm: historySettingsModule.historySettingsForm,
    loadedHistorySettings: null,
    ...globals,
  });
  vm.runInContext(names.map(scriptFunction).join('\n'), context);
  context.page = page;
  return context;
}

function keysIn(container) {
  return configEditsModule.elementFields(container.descendants().filter((node) => node.attrs.has('data-edit-key')))
    .map((field) => field.key);
}

const NOTIFICATION_CONFIG = {
  notification_schemas: {
    telegram: { fields: ['chat_id', 'events', 'disable_notification'], secrets: ['token'] },
  },
  notifications: {
    telegram: {
      enabled: false,
      fields: { chat_id: 123, events: ['STREAMER_ONLINE'], disable_notification: false },
      secrets: { token: true },
      test_available: true,
    },
  },
  notification_event_options: ['STREAMER_ONLINE', 'BET_WIN'],
};

test('every field of a drawn notification card has its edit key', () => {
  const context = loadScript(['drawNotificationCard', 'buildNotificationField']);
  const container = new Node('div');
  context.drawNotificationCard(context.$(container), 'telegram', NOTIFICATION_CONFIG);

  assert.deepEqual(keysIn(container), [
    'notification:telegram:enabled',
    'notification:telegram:chat_id',
    'notification:telegram:events',
    'notification:telegram:disable_notification',
    'notification:telegram:token',
  ]);
  // Each saved field (data-field) is one of them.
  const saved = container.descendants().filter((node) => node.attrs.has('data-field'));
  assert.equal(saved.length, 4);
  saved.forEach((node) => {
    assert.equal(node.getAttribute('data-edit-key'), `notification:telegram:${node.getAttribute('data-field')}`);
  });
});

function streamerRows(context, streamers, edited = {}) {
  const container = new Node('div');
  context.buildConfiguredStreamers(context.$(container), streamers, edited);
  return container;
}

function streamerContext() {
  return loadScript(['buildConfiguredStreamers'], {
    configuredStreamersSortable: {},
    makeSortable: () => ({}),
    updateWebConfig: () => {},
  });
}

test('every field of a drawn streamer row has its edit key', () => {
  const container = streamerRows(streamerContext(), [{ username: 'Alice', settings: {} }]);
  assert.deepEqual(keysIn(container), [
    'streamer:alice:favorite',
    'streamer:alice:make_predictions',
    'streamer:alice:follow_raid',
    'streamer:alice:claim_drops',
    'streamer:alice:claim_moments',
    'streamer:alice:streak_only',
    'streamer:alice:chat',
    'streamer:alice:points_limit',
  ]);
});

test('a username listed twice gets rows with keys of their own', () => {
  const container = streamerRows(streamerContext(), [
    { username: 'alice', settings: {} },
    { username: 'Alice', settings: {} },
    { username: 'bob', settings: {} },
  ]);
  const keys = keysIn(container);
  assert.equal(new Set(keys).size, keys.length);
  assert.ok(keys.includes('streamer:alice:chat'));
  assert.ok(keys.includes('streamer:alice#2:chat'));
  assert.ok(keys.includes('streamer:bob:chat'));
});

test('an edited Streak only box keeps the window it was edited against', () => {
  const context = streamerContext();
  // config.py had streak_only=15 when the box was drawn and unticked.
  const before = streamerRows(context, [{ username: 'alice', settings: { streak_only: 15 } }]);
  const box = before.descendants().find((node) => node.getAttribute('data-setting') === 'streak_only');
  assert.equal(box.dataMap['configured-value'], 15);

  // Redrawn from a config.py that now says streak_only=true.
  const after = streamerRows(context, [{ username: 'alice', settings: { streak_only: true } }], {
    'streamer:alice:streak_only': { element: box },
  });
  const rebuilt = after.descendants().find((node) => node.getAttribute('data-setting') === 'streak_only');
  assert.equal(rebuilt.dataMap['configured-value'], 15);
  // Not edited: the rebuilt box has config.py's value.
  const fresh = streamerRows(context, [{ username: 'alice', settings: { streak_only: true } }]);
  const freshBox = fresh.descendants().find((node) => node.getAttribute('data-setting') === 'streak_only');
  assert.equal(freshBox.dataMap['configured-value'], true);
});

test('the History form compares with what config.py holds now, even when kept', () => {
  const context = loadScript(['renderHistorySettings', 'showConfigValue', 'configEditKey']);
  context.renderHistorySettings({ retention_days: 30, import_analytics: true, retention_max_days: 3650 });
  const retention = context.page['history-retention-days'];
  assert.equal(retention.value, '30');
  assert.equal(context.loadedHistorySettings.retention_days, 30);

  // The user types 77, then another section's save redraws the tab from a
  // config.py whose History settings changed meanwhile.
  retention.value = '77';
  context.configEdits.mark('history-retention-days');
  context.renderHistorySettings({ retention_days: 90, import_analytics: false, retention_max_days: 3650 });

  assert.equal(retention.value, '77');
  assert.equal(context.loadedHistorySettings.retention_days, 90);
  assert.equal(context.loadedHistorySettings.import_analytics, false);
  // The untouched checkbox shows config.py's value.
  assert.equal(context.page['history-import-analytics'].props.checked, false);
});
