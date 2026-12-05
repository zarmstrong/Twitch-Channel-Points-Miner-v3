'use strict';

// The Config tab code in assets/script.js, run in plain Node.
//
// script.js is a page script: its top level draws charts from the page's
// globals, so Node can't load it whole the way it loads history.js. These
// tests take the functions and setup statements they need from its source
// and run them in a vm context with a small fake of the jQuery calls they
// make, a fake page and a fake server. So the production code runs: the
// edit handler, the section saves, the /config request queue and the redraw.
// Run with: node tests/js/config-tab-script.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const assets = path.join(__dirname, '..', '..', 'assets');
const configEditsSource = fs.readFileSync(path.join(assets, 'config_edits.js'), 'utf8');
const historySettingsSource = fs.readFileSync(path.join(assets, 'history_settings.js'), 'utf8');
const sourceSettingsSource = fs.readFileSync(path.join(assets, 'source_settings.js'), 'utf8');
const script = fs.readFileSync(path.join(assets, 'script.js'), 'utf8');

// The source of script.js's top-level function name, up to the next one.
function scriptFunction(name) {
  const start = script.indexOf(`\nfunction ${name}(`);
  assert.notEqual(start, -1, `script.js has no function ${name}`);
  const end = script.indexOf('\nfunction ', start + 1);
  return script.slice(start, end === -1 ? undefined : end);
}

// The source of the script.js statement that starts with first, up to the
// line (at its indentation) that closes it.
function scriptStatement(first, closing) {
  const start = script.indexOf(first);
  assert.notEqual(start, -1, `script.js has no ${first}`);
  const end = script.indexOf(closing, start);
  assert.notEqual(end, -1);
  return script.slice(start, end + closing.length);
}

// What a browser's number box takes as its value (HTML's "valid
// floating-point number"); other text it shows but reads as ''.
const VALID_NUMBER = /^-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/;

// The page whose focus Node.focus() moves: configTab() sets it. As in a
// browser, a focused node taken off the page loses the focus.
const focusOn = { page: null };

function blurInside(node) {
  const page = focusOn.page;
  if (page && page.focused && node.contains(page.focused)) page.focused = null;
}

// A DOM node with what the fake jQuery and config_edits.js use. display is
// the text a box shows; valueWrites counts writes to value, each of which
// replaces it.
class Node {
  constructor(tag, attributes = {}) {
    this.tag = tag;
    this.attrs = new Map(Object.entries(attributes).map(([name, value]) => [name, String(value)]));
    this.props = {};
    this.dataMap = {};
    this.handlers = [];
    this.children = [];
    this.parent = null;
    this.textContent = '';
    this.display = '';
    this.valueWrites = 0;
  }

  get value() {
    if (this.getAttribute('type') === 'number' && !VALID_NUMBER.test(this.display)) return '';
    return this.display;
  }

  set value(text) {
    this.display = String(text);
    this.valueWrites += 1;
  }

  get parentNode() {
    return this.parent;
  }

  get id() {
    return this.getAttribute('id') || '';
  }

  get disabled() {
    return this.props.disabled === true;
  }

  get attributes() {
    return [...this.attrs].map(([name, value]) => ({ name, value }));
  }

  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
  }

  hasAttribute(name) {
    return this.attrs.has(name);
  }

  setAttribute(name, value) {
    this.attrs.set(name, String(value));
  }

  removeAttribute(name) {
    this.attrs.delete(name);
  }

  focus() {
    if (focusOn.page && focusOn.page.root.contains(this)) focusOn.page.focused = this;
  }

  detach() {
    if (!this.parent) return;
    blurInside(this);
    const siblings = this.parent.children;
    siblings.splice(siblings.indexOf(this), 1);
    this.parent = null;
  }

  appendChild(node) {
    node.detach();
    node.parent = this;
    this.children.push(node);
  }

  replaceChild(added, removed) {
    added.detach();
    const index = this.children.indexOf(removed);
    assert.notEqual(index, -1);
    blurInside(removed);
    removed.parent = null;
    added.parent = this;
    this.children[index] = added;
  }

  contains(node) {
    for (let current = node; current; current = current.parent) {
      if (current === this) return true;
    }
    return false;
  }

  descendants() {
    return this.children.flatMap((child) => [child, ...child.descendants()]);
  }

  matches(selector) {
    return selector.split(',').some((one) => simpleSelector(one.trim())(this));
  }
}

// A test for one selector without spaces: tag, #id, .class, [attr], [attr="v"].
function simpleSelector(selector) {
  const match = /^(\w+)?((?:#[\w-]+|\.[\w-]+|\[[\w-]+(?:="[^"]*")?\])*)$/.exec(selector);
  assert.ok(match, `the fake can't match ${selector}`);
  const parts = [...match[2].matchAll(/#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g)];
  return (node) => (!match[1] || node.tag === match[1]) && parts.every((part) => {
    if (part[1]) return node.id === part[1];
    if (part[2]) return (node.getAttribute('class') || '').split(' ').includes(part[2]);
    return node.attrs.has(part[3]) && (part[4] === undefined || node.attrs.get(part[3]) === part[4]);
  });
}

// The nodes under roots that selector (with commas and spaces) picks.
function select(roots, selector) {
  const found = selector.split(',').flatMap((one) => {
    let nodes = roots;
    one.trim().split(/\s+/).forEach((part) => {
      const test = simpleSelector(part);
      nodes = nodes.flatMap((node) => node.descendants().filter(test));
    });
    return nodes;
  });
  return [...new Set(found)];
}

function element(tag, attributes = {}, children = []) {
  const node = new Node(tag, attributes);
  children.forEach((child) => node.appendChild(child));
  return node;
}

function cleanData(node) {
  [node, ...node.descendants()].forEach((item) => {
    item.dataMap = {};
    item.handlers = [];
  });
}

// The jQuery calls the Config tab code makes, on the page under root.
function fakeJQuery(root) {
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

    map(callback) {
      const results = this.nodes.map((node, index) => callback.call(node, index, node));
      return { get: () => results.filter((item) => item !== null && item !== undefined) };
    }

    filter(callback) {
      return new Wrapped(this.nodes.filter((node, index) => callback.call(node, index, node)));
    }

    find(selector) {
      return new Wrapped(select(this.nodes, selector));
    }

    children(selector) {
      const nodes = this.nodes.flatMap((node) => node.children);
      return new Wrapped(selector ? nodes.filter((node) => node.matches(selector)) : nodes);
    }

    closest(selector) {
      for (let node = this.nodes[0]; node; node = node.parent) {
        if (node.tag !== '#text' && node.matches(selector)) return new Wrapped([node]);
      }
      return new Wrapped([]);
    }

    detach() {
      this.nodes.forEach((node) => node.detach());
      return this;
    }

    // Like jQuery, remove() and empty() drop the data and handlers of what
    // they take out; detach() keeps them.
    remove() {
      this.nodes.forEach(cleanData);
      return this.detach();
    }

    empty() {
      return this.each(function () {
        this.children.slice().forEach((child) => {
          cleanData(child);
          child.detach();
        });
      });
    }

    on(events, ...rest) {
      const handler = rest.pop();
      const selector = rest[0] || null;
      return this.each(function () {
        this.handlers.push({ events: events.split(' '), selector, handler });
      });
    }

    change(handler) {
      return this.on('change', handler);
    }

    off() {
      return this.each(function () {
        this.handlers = [];
      });
    }

    hasClass(name) {
      return this.nodes.some((node) => (node.getAttribute('class') || '').split(' ').includes(name));
    }

    addClass(names) {
      return this.each(function () {
        const classes = new Set((this.getAttribute('class') || '').split(' ').filter(Boolean));
        names.split(' ').forEach((name) => classes.add(name));
        this.attrs.set('class', [...classes].join(' '));
      });
    }

    removeClass(names) {
      return this.each(function () {
        const removed = names.split(' ');
        const classes = (this.getAttribute('class') || '').split(' ').filter((name) => name && !removed.includes(name));
        this.attrs.set('class', classes.join(' '));
      });
    }

    toggleClass(name, on) {
      return on ? this.addClass(name) : this.removeClass(name);
    }

    // The sibling just before the first node, if it matches selector.
    prev(selector) {
      const node = this.nodes[0];
      const siblings = node && node.parent ? node.parent.children : [];
      const before = siblings[siblings.indexOf(node) - 1];
      return new Wrapped(before && before.matches(selector) ? [before] : []);
    }

    before(item) {
      const node = this.nodes[0];
      nodesOf(item).forEach((added) => {
        added.detach();
        added.parent = node.parent;
        node.parent.children.splice(node.parent.children.indexOf(node), 0, added);
      });
      return this;
    }

    attr(name, ...set) {
      if (typeof name === 'object') {
        Object.entries(name).forEach(([key, item]) => this.attr(key, item));
        return this;
      }
      if (!set.length) return this.nodes.length ? (this.nodes[0].getAttribute(name) ?? undefined) : undefined;
      return this.each(function () {
        if (set[0] === null) this.attrs.delete(name);
        else this.attrs.set(name, String(set[0]));
      });
    }

    prop(name, ...set) {
      if (!set.length) return this.nodes.length ? this.nodes[0].props[name] : undefined;
      return this.each(function () {
        this.props[name] = set[0];
      });
    }

    // Like jQuery: a value never set is read from the data-* attribute, as
    // true, false, null, a number or a string.
    data(name, ...set) {
      if (!set.length) {
        const node = this.nodes[0];
        if (!node) return undefined;
        if (Object.prototype.hasOwnProperty.call(node.dataMap, name)) return node.dataMap[name];
        const raw = node.getAttribute(`data-${name}`);
        if (raw === null) return undefined;
        if (raw === 'true') return true;
        if (raw === 'false') return false;
        if (raw === 'null') return null;
        return raw !== '' && String(Number(raw)) === raw ? Number(raw) : raw;
      }
      return this.each(function () {
        this.dataMap[name] = set[0];
      });
    }

    text(...set) {
      if (!set.length) return this.nodes.length ? this.nodes[0].textContent : '';
      return this.each(function () {
        this.textContent = String(set[0]);
      });
    }

    html() {
      return this;
    }

    val(...set) {
      if (!set.length) return this.nodes.length ? this.nodes[0].value : undefined;
      return this.each(function () {
        this.value = set[0] == null ? '' : String(set[0]);
      });
    }

    toggle() {
      return this;
    }

    append(...items) {
      const parent = this.nodes[0];
      items.forEach((item) => nodesOf(item).forEach((node) => parent.appendChild(node)));
      return this;
    }

    prepend(item) {
      const parent = this.nodes[0];
      nodesOf(item).reverse().forEach((node) => {
        node.detach();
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
    const nodes = select([root], arg);
    if (/^#[\w-]+$/.test(arg)) assert.equal(nodes.length, 1, `the page has no ${arg}`);
    return new Wrapped(nodes);
  }
  $.contains = (container, node) => container !== node && container.contains(node);
  return $;
}

// The Config tab's static sections, with the field ids script.js uses.
function configPage() {
  const input = (id, attributes = {}) => element('input', { id, ...attributes });
  const select = (id) => element('select', { id });
  const checkbox = (id) => input(id, { type: 'checkbox' });
  const form = (id, fields) => element('form', { id }, [...fields, element('button', { type: 'submit' })]);
  return element('body', {}, [
    element('div', { id: 'config-panel' }, [
      element('form', { id: 'add-streamer-form', class: 'config-add-form' }, [input('new-streamer'), element('button', { type: 'submit' })]),
      element('div', { id: 'configured-streamers' }),
      element('form', { id: 'add-category-form', class: 'config-add-form' }, [input('new-category'), element('button', { type: 'submit' })]),
      element('div', { id: 'configured-categories' }),
      form('category-settings-form', [
        input('category-limit', { type: 'number' }),
        select('category-sort'),
        input('category-refresh', { type: 'number' }),
        checkbox('category-drops-enabled'),
      ]),
      form('source-settings-form', [
        element('p', { id: 'source-settings-note' }),
        element('div', { id: 'source-settings-list' }),
        checkbox('category-drops-override-streamers'),
      ]),
      form('logging-settings-form', [
        select('console-log-level'),
        select('file-log-level'),
        checkbox('daily-report-enabled'),
        input('daily-report-time'),
      ]),
      form('update-settings-form', [
        checkbox('update-check-enabled'),
        input('update-check-interval', { type: 'number' }),
        checkbox('update-check-startup-only'),
      ]),
      form('login-settings-form', [checkbox('android-login-enabled')]),
      form('history-settings-form', [
        input('history-retention-days', { type: 'number' }),
        checkbox('history-import-analytics'),
        element('p', { id: 'history-retention-override' }),
      ]),
      element('div', { id: 'notification-settings' }),
      element('button', { id: 'restart-miner', type: 'button' }),
    ]),
  ]);
}

// config.py's settings as GET /config returns them.
function configReply(changes = {}) {
  return {
    streamers: [{ username: 'alice', settings: { points_limit: 100, chat: 'ONLINE' } }],
    categories: [],
    category: { limit: 10, sort: 'VIEWERS_DESC', refresh_interval_hours: 6, drops_enabled: false },
    sources: { streamers: true, followers: true, categories: false, badges: false, wildcard_categories: false },
    source_order: ['streamers', 'followers', 'categories', 'badges', 'wildcard_categories'],
    always_on_sources: [],
    locked_sources: [],
    sources_editable: true,
    category_drops_override_streamers: false,
    logging: { console_level: 'INFO', file_level: 'DEBUG', daily_report: false, daily_report_time: '09:00' },
    updates: { enabled: true, interval_hours: 24, startup_only: false },
    login: { android: false },
    history: { retention_days: 30, import_analytics: true, retention_max_days: 3650 },
    notification_schemas: { telegram: { fields: ['chat_id', 'events'], secrets: ['token'] } },
    notifications: {
      telegram: {
        enabled: false,
        fields: { chat_id: 123, events: [] },
        secrets: { token: false },
        test_available: false,
      },
    },
    notification_event_options: ['STREAMER_ONLINE'],
    ...changes,
  };
}

const TAB_FUNCTIONS = [
  'showConfigValue',
  'configFields',
  'rebuildConfigRows',
  'drawConfigList',
  'markConfigListStale',
  'configRowLocked',
  'keepConfigFocus',
  'refocusConfigField',
  'openConfigRows',
  'reopenConfigRows',
  'renderWebConfig',
  'configuredNames',
  'makeSortable',
  'renderConfiguredStreamers',
  'renderConfiguredCategories',
  'buildConfiguredCategories',
  'renderSourceSettings',
  'buildConfiguredStreamers',
  'renderHistorySettings',
  'renderNotificationSettings',
  'drawNotificationCard',
  'showNotificationEnabled',
  'buildNotificationField',
  'reportConfigRenderError',
  'reportConfigOutcomeUnknown',
  'loadWebConfig',
  'reportConfigLoad',
  'addWebConfigValue',
  'updateWebConfig',
  'saveCategorySettings',
  'saveLoggingSettings',
  'saveStreamerSettings',
  'saveNotificationSettings',
  'saveSourceSettings',
  'saveUpdateSettings',
  'toggleUpdateInterval',
  'restartMiner',
  'sendRestartRequest',
];

// The Config tab code from script.js on a fake page, with a fake server:
// server.answer(config) or server.fail(error) settles the oldest request.
function configTab() {
  const root = configPage();
  const sent = [];
  const timers = [];
  const messages = [];
  const errors = [];
  // The lists' Sortables, by container id: their drag callback and whether
  // they are disabled.
  const sortables = {};
  const page = {
    root,
    focused: null,
    get activeElement() {
      return this.focused || root;
    },
    body: root,
  };
  focusOn.page = page;
  const context = vm.createContext({
    $: Object.assign(fakeJQuery(root), {
      ajax(options) {
        const request = {};
        const reply = new Promise((resolve, reject) => {
          request.resolve = resolve;
          request.reject = reject;
        });
        reply.abort = () => {
          request.aborted = true;
        };
        request.url = options.url;
        request.payload = options.method === 'POST' && options.data !== undefined ? JSON.parse(options.data) : null;
        // The restart's callbacks; the Config tab's requests pass none.
        reply.then(
          (data) => options.success && options.success(data, 'success', reply),
          (error) => options.error && options.error(error),
        );
        sent.push(request);
        return reply;
      },
    }),
    setTimeout: (callback, ms) => timers.push({ callback, ms }),
    clearTimeout: () => {},
    document: page,
    window: { dispatchEvent: () => {} },
    CustomEvent: class CustomEvent {},
    console: { error: (...items) => errors.push(items) },
    showConfigMessage: (message, isError) => messages.push({ message, isError }),
    // What makeSortable() passes its onEnd to.
    Sortable: {
      create(container, options) {
        const sortable = {
          onEnd: options.onEnd,
          disabled: false,
          option(name, value) {
            assert.equal(name, 'disabled');
            sortable.disabled = value;
          },
        };
        sortables[container.id] = sortable;
        return sortable;
      },
    },
    sendTestNotification: () => {},
    showConfirmDialog: () => {},
    loadedHistorySettings: null,
  });
  // The page loads these before script.js, so their globals are the page's.
  vm.runInContext(configEditsSource, context);
  vm.runInContext(historySettingsSource, context);
  vm.runInContext(sourceSettingsSource, context);
  vm.runInContext([
    scriptStatement('var configLoaded = false;', '\n'),
    scriptStatement('var webConfigState = null;', '\n'),
    scriptStatement('var configEdits = createConfigEdits();', '\n'),
    scriptStatement('var pendingOrders = createPendingOrders();', '\n'),
    scriptStatement('var configuredStreamersSortable = null;', '\n'),
    scriptStatement('var configuredCategoriesSortable = null;', '\n'),
    scriptStatement('var sourceSettingsSortable = null;', '\n'),
    scriptStatement('var SOURCE_LABELS = {', '\n};\n'),
    scriptStatement('var CONFIG_REQUEST_TIMEOUT_MS', '\n'),
    scriptStatement('var CONFIG_RELOAD_DELAY_MS', '\n'),
    scriptStatement('var configRequests = createConfigRequests({', '\n});\n'),
    ...TAB_FUNCTIONS.map(scriptFunction),
  ].join('\n'), context);
  // The page's edit handler and the startup-only switch's, as script.js
  // registers them.
  vm.runInContext(scriptStatement("$('#config-panel').on('input change'", '\n    });\n'), context);
  vm.runInContext(scriptStatement("$('#config-panel').on('change', '[data-notification-enabled]'", '\n    });\n'), context);
  vm.runInContext(scriptStatement("$('#update-check-startup-only').change(toggleUpdateInterval);", '\n'), context);

  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const tab = {
    context,
    root,
    sent,
    timers,
    messages,
    errors,
    sortables,
    settle,
    $: context.$,
    field: (selector) => {
      const nodes = select([root], selector);
      assert.equal(nodes.length, 1, selector);
      return nodes[0];
    },
    // The user changes a field: its value, then the input event.
    change(selector, value) {
      const node = tab.field(selector);
      if (typeof value === 'boolean') node.props.checked = value;
      else node.value = value;
      const panel = tab.field('#config-panel');
      panel.handlers
        .filter((item) => (item.events.includes('input') || item.events.includes('change')) && node.matches(item.selector))
        .forEach((item) => item.handler.call(node, {}));
      node.handlers.filter((item) => item.events.includes('change'))
        .forEach((item) => item.handler.call(node, {}));
    },
    async answer(config) {
      await settle();
      sent[sent.length - 1].resolve(config);
      await settle();
    },
    async fail(error) {
      await settle();
      sent[sent.length - 1].reject(error);
      await settle();
    },
    submit(formId, saver) {
      context[saver].call(tab.field(`#${formId}`), { preventDefault() {} });
    },
    // The user drags the rows of #listId into the order of names, read with
    // nameOf(row); SortableJS moves the rows, then calls onEnd. (It does so
    // even when the Sortable is disabled, which a real one wouldn't let
    // start, to check onEnd's own guard.)
    drag(listId, names, nameOf) {
      const list = tab.field(`#${listId}`);
      const rows = list.children.slice();
      // A repeated name takes its rows in order.
      const moved = [];
      names.forEach((name) => moved.push(rows.find((row) => nameOf(row) === name && !moved.includes(row))));
      assert.ok(moved.every(Boolean));
      list.children = moved.concat(rows.filter((row) => !moved.includes(row)));
      sortables[listId].onEnd({ oldIndex: 0, newIndex: 1 });
    },
    // The user clicks a node that has a click handler.
    click(selector) {
      const node = tab.field(selector);
      const handlers = node.handlers.filter((item) => item.events.includes('click'));
      assert.ok(handlers.length, `nothing handles a click on ${selector}`);
      handlers.forEach((item) => item.handler.call(node, {}));
    },
    rowNames(listId, nameOf) {
      return tab.field(`#${listId}`).children.map(nameOf);
    },
  };
  return tab;
}

async function loadedTab() {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply());
  assert.equal(tab.context.configLoaded, true);
  return tab;
}

// After a request with no answer, the tab waits before reloading: the miner
// may still write it. Fires that wait, checking the reload is sent only then.
async function fireReloadDelay(tab) {
  const sentBefore = tab.sent.length;
  // The last request is still the one that got no answer.
  assert.notEqual(tab.sent[sentBefore - 1].payload, null);
  const delay = tab.timers[tab.timers.length - 1];
  assert.equal(delay.ms, 2000);
  await tab.settle();
  assert.equal(tab.sent.length, sentBefore);
  delay.callback();
  await tab.settle();
  assert.equal(tab.sent.length, sentBefore + 1);
  assert.equal(tab.sent[sentBefore].payload, null);
}

const STREAMER_POINTS = '.config-streamer[data-username="alice"] [data-setting="points_limit"]';
const TOKEN = '.notification-config[data-provider="telegram"] [data-field="token"]';

test('the tab is drawn from config.py', async () => {
  const tab = await loadedTab();
  assert.equal(tab.field('#console-log-level').value, 'INFO');
  assert.equal(tab.field('#category-limit').value, '10');
  assert.equal(tab.field(STREAMER_POINTS).value, '100');
  assert.equal(tab.field('#history-retention-days').value, '30');
  assert.equal(tab.field(TOKEN).value, '');
});

test('saving one section keeps the unsaved edits of the others', async () => {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.change(STREAMER_POINTS, '1e');
  tab.change(TOKEN, 'typed-secret');
  tab.change('#history-retention-days', '77');
  tab.change('#category-limit', '42');
  const typedToken = tab.field(TOKEN);
  const typedPoints = tab.field(STREAMER_POINTS);
  const typedPointsWrites = typedPoints.valueWrites;

  tab.submit('category-settings-form', 'saveCategorySettings');
  await tab.settle();
  assert.equal(tab.sent[1].payload.action, 'update_category');
  assert.equal(tab.sent[1].payload.values.limit, 42);
  // config.py changed elsewhere meanwhile too.
  await tab.answer(configReply({
    category: { limit: 42, sort: 'VIEWERS_DESC', refresh_interval_hours: 6, drops_enabled: false },
    logging: { console_level: 'WARNING', file_level: 'INFO', daily_report: false, daily_report_time: '09:00' },
    history: { retention_days: 90, import_analytics: false, retention_max_days: 3650 },
    notifications: {
      telegram: { enabled: false, fields: { chat_id: 456, events: [] }, secrets: { token: true }, test_available: false },
    },
  }));

  assert.deepEqual(tab.errors, []);
  assert.deepEqual(tab.messages, [{ message: 'Category settings were saved. Restart the miner to apply them.', isError: false }]);
  // The user's edits stay, the user's own elements in the rebuilt rows.
  assert.equal(tab.field('#console-log-level').value, 'ERROR');
  assert.equal(tab.field(STREAMER_POINTS), typedPoints);
  // The unfinished number shows as typed: nothing wrote the box's value.
  assert.equal(typedPoints.display, '1e');
  assert.equal(typedPoints.value, '');
  assert.equal(typedPoints.valueWrites, typedPointsWrites);
  assert.equal(tab.field(TOKEN), typedToken);
  assert.equal(typedToken.value, 'typed-secret');
  assert.equal(typedToken.getAttribute('placeholder'), 'Configured — leave blank to keep');
  assert.equal(tab.field('#history-retention-days').value, '77');
  // Fields nobody edited show config.py's new values.
  assert.equal(tab.field('#file-log-level').value, 'INFO');
  assert.equal(tab.field('[data-field="chat_id"]').value, '456');
  assert.equal(tab.field('#history-import-analytics').props.checked, false);
  // The History save compares with what config.py holds now.
  assert.equal(tab.context.loadedHistorySettings.retention_days, 90);
  // The saved section is config.py's again, and redrawn from it next time.
  assert.equal(tab.context.configEdits.isEdited('category-limit'), false);
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);

  // Saving the logging section next clears its own edit only.
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  assert.equal(tab.sent[2].payload.values.console_level, 'ERROR');
  await tab.answer(configReply({
    logging: { console_level: 'ERROR', file_level: 'INFO', daily_report: false, daily_report_time: '09:00' },
  }));
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), false);
  assert.equal(tab.field(TOKEN), typedToken);
  assert.equal(typedToken.value, 'typed-secret');
});

test('a failed save keeps every edit and reloads the tab', async () => {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.change(TOKEN, 'typed-secret');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.fail({ status: 400, responseJSON: { error: 'refused' } });
  assert.deepEqual(tab.messages, [{ message: 'refused', isError: true }]);
  // The resync, right away: the miner answered.
  assert.equal(tab.sent[2].payload, null);
  assert.ok(tab.timers.every((timer) => timer.ms !== 2000));
  await tab.answer(configReply({
    logging: { console_level: 'WARNING', file_level: 'INFO', daily_report: false, daily_report_time: '09:00' },
  }));
  assert.equal(tab.field('#console-log-level').value, 'ERROR');
  assert.equal(tab.field('#file-log-level').value, 'INFO');
  assert.equal(tab.field(TOKEN).value, 'typed-secret');
});

test('a reply the tab cannot draw still reports the save and keeps the typed fields', async () => {
  const tab = await loadedTab();
  tab.change(TOKEN, 'typed-secret');
  const typedToken = tab.field(TOKEN);
  const button = tab.field('#logging-settings-form button');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  assert.equal(button.props.disabled, true);
  // The notification settings are missing from the reply: drawing the card throws.
  await tab.answer(configReply({ notifications: {} }));

  assert.equal(button.props.disabled, false);
  assert.equal(tab.messages[0].isError, false);
  assert.match(tab.messages[1].message, /could not be fully redrawn/);
  assert.equal(tab.messages[1].isError, true);
  // The old card is back, with what the user typed.
  assert.equal(tab.field(TOKEN), typedToken);
  assert.equal(typedToken.value, 'typed-secret');
  assert.equal(tab.context.configEdits.isEdited('notification:telegram:token'), true);
});

test('a save with no answer reloads instead of reporting a failure', async () => {
  const tab = await loadedTab();
  tab.field('#new-streamer').value = 'carol';
  tab.context.addWebConfigValue('streamers', tab.$('#new-streamer'));
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload, { action: 'add', kind: 'streamers', value: 'carol' });
  // The request's timer fires: no answer in time.
  const timer = tab.timers[tab.timers.length - 1];
  assert.equal(timer.ms, 60 * 1000);
  timer.callback();
  await tab.settle();

  assert.equal(tab.sent[1].aborted, true);
  assert.match(tab.messages[0].message, /may or may not have been saved/);
  // config.py did get carol: the reload, after a short wait, shows her.
  await fireReloadDelay(tab);
  assert.equal(tab.sent[2].payload, null);
  await tab.answer(configReply({
    streamers: [
      { username: 'alice', settings: {} },
      { username: 'carol', settings: {} },
    ],
  }));
  assert.equal(select([tab.root], '.config-streamer[data-username="carol"]').length, 1);
});

test('a section save with no answer reloads and keeps its edits', async () => {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  assert.equal(tab.sent[1].aborted, true);
  assert.deepEqual(tab.messages.map((item) => item.isError), [true]);
  assert.match(tab.messages[0].message, /may or may not have been saved/);
  await fireReloadDelay(tab);
  assert.equal(tab.sent[2].payload, null);
  await tab.answer(configReply({
    logging: { console_level: 'ERROR', file_level: 'WARNING', daily_report: false, daily_report_time: '09:00' },
  }));
  assert.equal(tab.field('#file-log-level').value, 'WARNING');
  assert.equal(tab.field('#console-log-level').value, 'ERROR');
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);
});

test('the add forms are not tracked as edits', async () => {
  const tab = await loadedTab();
  tab.change('#new-streamer', 'carol');
  assert.equal(tab.context.configEdits.keys().length, 0);
});

test('a username listed twice gets rows with keys of their own', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: [
      { username: 'alice', settings: {} },
      { username: 'Alice', settings: {} },
    ],
  }));
  const keys = select([tab.root], '#configured-streamers [data-edit-key]').map((node) => node.getAttribute('data-edit-key'));
  assert.equal(new Set(keys).size, keys.length);
  assert.ok(keys.includes('streamer:alice:chat'));
  assert.ok(keys.includes('streamer:alice#2:chat'));
});

test('an edited Streak only box saves the window its label shows', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: [{ username: 'alice', settings: { streak_only: 15 } }] }));
  const box = '.config-streamer[data-username="alice"] [data-setting="streak_only"]';
  assert.equal(tab.field(box).getAttribute('data-configured-value'), '15');
  tab.change(box, false);
  tab.change(box, true);
  const kept = tab.field(box);

  // Redrawn from a config.py whose window is 30 now.
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: [{ username: 'alice', settings: { streak_only: 30 } }] }));
  assert.equal(tab.field(box), kept);
  assert.equal(kept.props.checked, true);
  assert.match(kept.parent.textContent, /\(30 min\)/);
  tab.context.saveStreamerSettings.call(tab.field('.config-streamer[data-username="alice"] .save-streamer-settings'));
  await tab.settle();
  assert.equal(tab.sent[2].payload.settings.streak_only, 30);
});

const SOURCE_ROW = (row) => row.getAttribute('data-source-row');
const STREAMER_ROW = (row) => row.getAttribute('data-username');
const CATEGORY_ROW = (row) => row.descendants().find((node) => (node.getAttribute('class') || '').includes('config-item-name')).textContent;

test('a dragged source order survives another section\'s save and is saved', async () => {
  const tab = await loadedTab();
  const dragged = ['followers', 'streamers', 'categories', 'badges', 'wildcard_categories'];
  tab.drag('source-settings-list', dragged, SOURCE_ROW);
  tab.change('[data-source="categories"]', true);

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  assert.deepEqual(tab.rowNames('source-settings-list', SOURCE_ROW), dragged);
  assert.equal(tab.field('[data-source="categories"]').props.checked, true);

  tab.submit('source-settings-form', 'saveSourceSettings');
  await tab.settle();
  assert.deepEqual([...tab.sent[2].payload.order], dragged);
  assert.equal(tab.sent[2].payload.values.categories, true);
  await tab.answer(configReply({
    sources: { streamers: true, followers: true, categories: true, badges: false, wildcard_categories: false },
    source_order: dragged,
  }));
  assert.equal(tab.context.configEdits.isEdited('source-order'), false);
  assert.equal(tab.context.configEdits.isEdited('source:categories'), false);
});

test('a source order shown read-only is config.py\'s', async () => {
  const tab = await loadedTab();
  tab.drag('source-settings-list', ['followers', 'streamers'], SOURCE_ROW);
  tab.context.loadWebConfig();
  await tab.answer(configReply({ sources_editable: false }));
  assert.deepEqual(tab.rowNames('source-settings-list', SOURCE_ROW), configReply().source_order);
  assert.equal(tab.context.configEdits.isEdited('source-order'), false);
});

const THREE_STREAMERS = ['alice', 'bob', 'carol'].map((username) => ({ username, settings: {} }));

test('a streamer drag waiting behind another save is not undone by its reply', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: THREE_STREAMERS }));

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  tab.drag('configured-streamers', ['bob', 'carol', 'alice'], STREAMER_ROW);
  // The logging reply comes first, from config.py's old order.
  await tab.answer(configReply({ streamers: THREE_STREAMERS }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['bob', 'carol', 'alice']);
  // Then the reorder is sent and saved.
  assert.deepEqual([...tab.sent[2].payload.usernames], ['bob', 'carol', 'alice']);
  const saved = ['bob', 'carol', 'alice'].map((username) => ({ username, settings: {} }));
  await tab.answer(configReply({ streamers: saved }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['bob', 'carol', 'alice']);

  // A refused reorder shows config.py's order again.
  tab.drag('configured-streamers', ['carol', 'bob', 'alice'], STREAMER_ROW);
  await tab.fail({ status: 400, responseJSON: { error: 'refused' } });
  assert.equal(tab.sent[4].payload, null);
  await tab.answer(configReply({ streamers: saved }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['bob', 'carol', 'alice']);
});

test('a category drag waiting behind another save is not undone by its reply', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess', 'Art', 'Music'] }));

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  tab.drag('configured-categories', ['Music', 'Chess', 'Art'], CATEGORY_ROW);
  await tab.answer(configReply({ categories: ['Chess', 'Art', 'Music'] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Music', 'Chess', 'Art']);
  assert.deepEqual([...tab.sent[2].payload.categories], ['Music', 'Chess', 'Art']);
  await tab.answer(configReply({ categories: ['Music', 'Chess', 'Art'] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Music', 'Chess', 'Art']);
});

test('a reorder waiting behind an add or a remove sends config.py\'s list then', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: THREE_STREAMERS }));

  tab.field('#new-streamer').value = 'dave';
  tab.context.addWebConfigValue('streamers', tab.$('#new-streamer'));
  await tab.settle();
  tab.drag('configured-streamers', ['carol', 'alice', 'bob'], STREAMER_ROW);
  const withDave = ['alice', 'bob', 'carol', 'dave'].map((username) => ({ username, settings: {} }));
  await tab.answer(configReply({ streamers: withDave }));
  // dave is shown and sent, after the row config.py puts before him.
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['carol', 'dave', 'alice', 'bob']);
  assert.deepEqual([...tab.sent[2].payload.usernames], ['carol', 'dave', 'alice', 'bob']);
  const reordered = ['carol', 'dave', 'alice', 'bob'].map((username) => ({ username, settings: {} }));
  await tab.answer(configReply({ streamers: reordered }));

  // A remove waiting first: the reorder leaves the removed streamer out.
  tab.context.updateWebConfig({ action: 'remove', kind: 'streamers', value: 'dave' }, 'dave was removed.');
  await tab.settle();
  tab.drag('configured-streamers', ['bob', 'carol', 'dave', 'alice'], STREAMER_ROW);
  await tab.answer(configReply({ streamers: reordered.filter((item) => item.username !== 'dave') }));
  assert.deepEqual([...tab.sent[4].payload.usernames], ['bob', 'carol', 'alice']);
});

test('a category reorder waiting behind an add sends the added category too', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess', 'Art'] }));
  tab.field('#new-category').value = 'Music';
  tab.context.addWebConfigValue('categories', tab.$('#new-category'));
  await tab.settle();
  tab.drag('configured-categories', ['Art', 'Chess'], CATEGORY_ROW);
  await tab.answer(configReply({ categories: ['Chess', 'Art', 'Music'] }));
  assert.deepEqual([...tab.sent[2].payload.categories], ['Art', 'Music', 'Chess']);
});

test('selected notification events survive another section\'s save and are saved', async () => {
  const telegram = (events) => ({
    telegram: { enabled: true, fields: { chat_id: 123, events }, secrets: { token: true }, test_available: true },
  });
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ notifications: telegram([]) }));
  const capsule = '.notification-config[data-provider="telegram"] .event-capsule[data-event="STREAMER_ONLINE"]';
  assert.equal(tab.field(capsule).getAttribute('aria-pressed'), 'false');
  tab.click(capsule);
  assert.equal(tab.field(capsule).getAttribute('aria-pressed'), 'true');

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  await tab.answer(configReply({ notifications: telegram([]) }));
  assert.equal(tab.field(capsule).getAttribute('aria-pressed'), 'true');

  tab.context.saveNotificationSettings.call(tab.field('.notification-config[data-provider="telegram"] .save-notification'));
  await tab.settle();
  const values = tab.sent[2].payload.values;
  assert.equal(tab.sent[2].payload.action, 'update_notification');
  assert.equal(values.enabled, true);
  assert.deepEqual([...values.events], ['STREAMER_ONLINE']);
  // A blank secret keeps the configured one.
  assert.equal('token' in values, false);
  await tab.answer(configReply({ notifications: telegram(['STREAMER_ONLINE']) }));
  assert.equal(tab.context.configEdits.isEdited('notification:telegram:events'), false);
  assert.equal(tab.field(capsule).getAttribute('aria-pressed'), 'true');
});

test('a notification turned off shows config.py\'s cleared settings once saved', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    notifications: {
      telegram: { enabled: true, fields: { chat_id: 123, events: ['STREAMER_ONLINE'] }, secrets: { token: true }, test_available: true },
    },
  }));
  const card = '.notification-config[data-provider="telegram"]';
  tab.change(`${card} [data-notification-enabled]`, false);
  tab.context.saveNotificationSettings.call(tab.field(`${card} .save-notification`));
  await tab.settle();
  assert.equal(tab.sent[1].payload.values.enabled, false);
  // config.py has telegram=None now.
  await tab.answer(configReply());
  assert.equal(tab.field(`${card} [data-notification-enabled]`).props.checked, false);
  assert.equal(tab.field(`${card} .tag`).textContent, 'Disabled');
  assert.equal(tab.field(`${card} .event-capsule[data-event="STREAMER_ONLINE"]`).getAttribute('aria-pressed'), 'false');
  assert.equal(tab.field(`${card} [data-field="token"]`).getAttribute('placeholder'), '');
  assert.equal(tab.context.configEdits.keys().length, 0);
});

test('a category listed twice can be dragged', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess', 'Art', 'Chess'] }));
  tab.drag('configured-categories', ['Art', 'Chess', 'Chess'], CATEGORY_ROW);
  await tab.settle();
  assert.deepEqual([...tab.sent[1].payload.categories], ['Art', 'Chess', 'Chess']);
  // Before and after its reply, the rows are in the dragged order.
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Art', 'Chess', 'Chess']);
  await tab.answer(configReply({ categories: ['Art', 'Chess', 'Chess'] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Art', 'Chess', 'Chess']);
});

test('a reorder waiting behind an add whose answer was lost includes the added streamer', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: THREE_STREAMERS }));

  tab.field('#new-streamer').value = 'dave';
  tab.context.addWebConfigValue('streamers', tab.$('#new-streamer'));
  await tab.settle();
  tab.drag('configured-streamers', ['carol', 'alice', 'bob'], STREAMER_ROW);
  // The add's answer never comes, though config.py got dave.
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  assert.match(tab.messages[0].message, /may or may not have been saved/);
  // config.py is read again, after a short wait, before the reorder is sent.
  await fireReloadDelay(tab);
  assert.equal(tab.sent[2].payload, null);
  const withDave = ['alice', 'bob', 'carol', 'dave'].map((username) => ({ username, settings: {} }));
  await tab.answer(configReply({ streamers: withDave }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['carol', 'dave', 'alice', 'bob']);
  assert.deepEqual([...tab.sent[3].payload.usernames], ['carol', 'dave', 'alice', 'bob']);
});

test('a field a save leaves out because it is disabled keeps its edit', async () => {
  const tab = await loadedTab();
  tab.change('#update-check-interval', '72');
  tab.change('#update-check-startup-only', true);
  assert.equal(tab.field('#update-check-interval').props.disabled, true);
  tab.submit('update-settings-form', 'saveUpdateSettings');
  await tab.settle();
  assert.deepEqual({ ...tab.sent[1].payload.values }, { enabled: true, startup_only: true });
  // Changed again before the reply.
  tab.change('#update-check-startup-only', false);
  assert.equal(tab.field('#update-check-interval').props.disabled, false);
  await tab.answer(configReply({ updates: { enabled: true, interval_hours: 24, startup_only: true } }));

  assert.equal(tab.field('#update-check-interval').value, '72');
  assert.equal(tab.field('#update-check-interval').props.disabled, false);
  assert.equal(tab.field('#update-check-startup-only').props.checked, false);
  assert.equal(tab.context.configEdits.isEdited('update-check-interval'), true);
  // The enabled box was sent: it shows config.py's value again.
  assert.equal(tab.context.configEdits.isEdited('update-check-enabled'), false);
});

test('repeated entries of the username __proto__ keep their own edits', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: [
      { username: '__proto__', settings: { points_limit: 100 } },
      { username: '__proto__', settings: { points_limit: 200 } },
    ],
  }));
  const boxes = () => select([tab.root], '.config-streamer[data-username="__proto__"] [data-setting="points_limit"]');
  const [first, second] = boxes();
  assert.notEqual(first.getAttribute('data-edit-key'), second.getAttribute('data-edit-key'));
  first.value = '111';
  tab.context.configEdits.mark(first.getAttribute('data-edit-key'));
  second.value = '222';
  tab.context.configEdits.mark(second.getAttribute('data-edit-key'));

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  await tab.answer(configReply({
    streamers: [
      { username: '__proto__', settings: { points_limit: 100 } },
      { username: '__proto__', settings: { points_limit: 200 } },
    ],
  }));
  assert.deepEqual(boxes().map((box) => box.value), ['111', '222']);
});

test('a notification\'s tag follows its Enabled box, also through another section\'s save', async () => {
  const tab = await loadedTab();
  const card = '.notification-config[data-provider="telegram"]';
  assert.equal(tab.field(`${card} .tag`).textContent, 'Disabled');
  tab.change(`${card} [data-notification-enabled]`, true);
  assert.equal(tab.field(`${card} .tag`).textContent, 'Enabled');

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  // config.py still has it off, but the box the user ticked is kept.
  assert.equal(tab.field(`${card} [data-notification-enabled]`).props.checked, true);
  assert.equal(tab.field(`${card} .tag`).textContent, 'Enabled');
  tab.change(`${card} [data-notification-enabled]`, false);
  assert.equal(tab.field(`${card} .tag`).textContent, 'Disabled');
});

test('the field being typed in keeps the focus through another section\'s save', async () => {
  const tab = await loadedTab();
  const typed = tab.field(STREAMER_POINTS);
  typed.focus();
  tab.change(STREAMER_POINTS, '250');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  assert.equal(tab.field(STREAMER_POINTS), typed);
  assert.equal(tab.context.document.activeElement, typed);
});

test('a focused field the user has not changed gives the focus to its rebuilt field', async () => {
  const tab = await loadedTab();
  const old = tab.field(TOKEN);
  old.focus();
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  const rebuilt = tab.field(TOKEN);
  assert.notEqual(rebuilt, old);
  assert.equal(tab.context.document.activeElement, rebuilt);
});

test('the focused field keeps the focus when the reply cannot be drawn', async () => {
  const tab = await loadedTab();
  const typed = tab.field(TOKEN);
  typed.focus();
  tab.change(TOKEN, 'typed-secret');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  // Drawing the notification cards throws; the old card is put back.
  await tab.answer(configReply({ notifications: {} }));
  assert.equal(tab.field(TOKEN), typed);
  assert.equal(tab.context.document.activeElement, typed);
});

test('a restart waits for the saves made before it', async () => {
  const tab = await loadedTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  tab.change('#update-check-interval', '48');
  tab.submit('update-settings-form', 'saveUpdateSettings');
  tab.context.restartMiner();
  await tab.settle();
  assert.equal(tab.field('#restart-miner').props.disabled, true);
  // Only the logging save is out; the update save and the restart wait.
  assert.deepEqual(tab.sent.slice(1).map((request) => request.payload && request.payload.action), ['update_logging']);
  await tab.answer(configReply());
  assert.deepEqual(tab.sent.slice(2).map((request) => request.payload && request.payload.action), ['update_updates']);
  await tab.answer(configReply({ updates: { enabled: true, interval_hours: 48, startup_only: false } }));
  assert.equal(tab.sent.length, 4);
  assert.equal(tab.sent[3].url, '/config/restart');
});

const WAITING_TO_RESTART = "Waiting for the Config tab's saves to finish before restarting...";

test('a restart behind a save in flight says it is waiting for it', async () => {
  const tab = await loadedTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  const messagesBefore = tab.messages.length;
  tab.context.restartMiner();
  await tab.settle();
  assert.deepEqual(tab.messages.slice(messagesBefore), [{ message: WAITING_TO_RESTART, isError: false }]);
  // The restart is not sent until the save is answered.
  assert.deepEqual(tab.sent.map((request) => request.url), ['/config', '/config']);
  await tab.answer(configReply());
  assert.equal(tab.sent.length, 3);
  assert.equal(tab.sent[2].url, '/config/restart');
});

test('a restart with no Config requests waiting is sent without a waiting message', async () => {
  const tab = await loadedTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  await tab.settle();
  tab.context.restartMiner();
  await tab.settle();
  assert.deepEqual(tab.messages.filter((item) => item.message === WAITING_TO_RESTART), []);
  assert.equal(tab.sent.length, 2);
  assert.equal(tab.sent[1].url, '/config/restart');
});

// The restart was accepted, or got no answer at all (status 0).
for (const [outcome, settleRestart] of [
  ['accepted', (tab) => tab.answer({ ok: true })],
  ['unanswered', (tab) => tab.fail({ status: 0 })],
]) {
  test(`a save made after a restart waits until the restart is ${outcome}`, async () => {
    const tab = await loadedTab();
    tab.context.showConfirmDialog = (options) => options.onConfirm();
    const probes = [];
    tab.context.minerInstanceOf = () => 'accepting-instance';
    tab.context.waitForMinerRestart = (previousInstance) => probes.push(previousInstance);
    tab.context.restartMiner();
    await tab.settle();
    assert.deepEqual(tab.sent.map((request) => request.url), ['/config', '/config/restart']);
    tab.submit('logging-settings-form', 'saveLoggingSettings');
    await tab.settle();
    // The save is not sent while the restart is unanswered.
    assert.equal(tab.sent.length, 2);
    await settleRestart(tab);
    assert.equal(probes.length, 1);
    assert.equal(tab.sent.length, 3);
    assert.equal(tab.sent[2].payload.action, 'update_logging');
  });
}

test('a restart that never answers lets the saves after it go after the request timeout', async () => {
  const tab = await loadedTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  tab.context.restartMiner();
  await tab.settle();
  assert.equal(tab.sent[1].url, '/config/restart');
  const timer = tab.timers[tab.timers.length - 1];
  assert.equal(timer.ms, 60 * 1000);
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  assert.equal(tab.sent.length, 2);
  const messagesBefore = tab.messages.length;
  timer.callback();
  await tab.settle();
  assert.equal(tab.sent.length, 3);
  assert.equal(tab.sent[2].payload.action, 'update_logging');
  // The restart itself is still waited for: nothing is reported, and the
  // button stays disabled.
  assert.deepEqual(tab.messages.slice(messagesBefore), []);
  assert.equal(tab.field('#restart-miner').props.disabled, true);
});

test('a restart that throws re-enables the button and lets the saves after it go', async () => {
  const tab = await loadedTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  const ajax = tab.$.ajax;
  tab.$.ajax = () => {
    throw new Error('no ajax');
  };
  tab.context.restartMiner();
  await tab.settle();
  tab.$.ajax = ajax;
  assert.equal(tab.field('#restart-miner').props.disabled, false);
  assert.deepEqual(tab.messages[tab.messages.length - 1], { message: 'Unable to request a restart.', isError: true });
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  assert.equal(tab.sent[tab.sent.length - 1].payload.action, 'update_logging');
});

test('a section that cannot be drawn leaves the others drawn from the reply', async () => {
  const tab = await loadedTab();
  tab.change(STREAMER_POINTS, '250');
  tab.change(TOKEN, 'typed-secret');
  tab.change('#console-log-level', 'ERROR');
  // An edit of a field no longer on the tab, which keep() drops.
  tab.context.configEdits.mark('gone-field');
  const typedPoints = tab.field(STREAMER_POINTS);
  const drawStreamers = tab.context.renderConfiguredStreamers;
  const broken = new Error('streamer rows broke');
  let throws = 1;
  tab.context.renderConfiguredStreamers = function (...items) {
    if (throws > 0) {
      throws -= 1;
      throw broken;
    }
    return drawStreamers.apply(this, items);
  };

  tab.submit('category-settings-form', 'saveCategorySettings');
  await tab.answer(configReply({
    streamers: [{ username: 'bob', settings: {} }],
    categories: ['Art'],
    category: { limit: 42, sort: 'VIEWERS_DESC', refresh_interval_hours: 6, drops_enabled: false },
    logging: { console_level: 'WARNING', file_level: 'INFO', daily_report: false, daily_report_time: '09:00' },
    notifications: {
      telegram: { enabled: false, fields: { chat_id: 456, events: [] }, secrets: { token: true }, test_available: false },
    },
  }));

  // The streamer rows keep what they showed, with the user's edit.
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['alice']);
  assert.equal(tab.field(STREAMER_POINTS), typedPoints);
  assert.equal(typedPoints.value, '250');
  // Only they are marked stale, with their Remove buttons disabled.
  assert.deepEqual(staleLists(tab), ['configured-streamers']);
  assert.equal(tab.field('.config-streamer[data-username="alice"] .remove-streamer').disabled, true);
  assert.equal(tab.sortables['configured-streamers'].disabled, true);
  assert.equal(tab.sortables['configured-categories'].disabled, false);
  assert.equal(tab.sortables['source-settings-list'].disabled, false);
  // The other sections are drawn from the reply.
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Art']);
  assert.equal(tab.field('#category-limit').value, '42');
  assert.equal(tab.field('#file-log-level').value, 'INFO');
  assert.equal(tab.field('#console-log-level').value, 'ERROR');
  assert.equal(tab.field('[data-field="chat_id"]').value, '456');
  assert.equal(tab.field(TOKEN).value, 'typed-secret');
  assert.equal(tab.field(TOKEN).getAttribute('placeholder'), 'Configured — leave blank to keep');
  // keep() ran: edits of fields on the tab stay, the gone one is dropped.
  assert.equal(tab.context.configEdits.isEdited(typedPoints.getAttribute('data-edit-key')), true);
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);
  assert.equal(tab.context.configEdits.isEdited('gone-field'), false);
  // The save is reported, and so is the error.
  assert.equal(tab.messages[0].isError, false);
  assert.match(tab.messages[1].message, /could not be fully redrawn/);
  assert.equal(tab.messages[1].isError, true);
  assert.equal(tab.errors.length, 1);
  assert.equal(tab.errors[0][1], broken);
});

// The row of #configured-categories that shows name.
function categoryRow(tab, name) {
  const rows = tab.field('#configured-categories').children.filter((row) => CATEGORY_ROW(row) === name);
  assert.equal(rows.length, 1, name);
  return rows[0];
}

// The user clicks the Remove button of the category row that shows name;
// returns the dialogs it opened.
function clickRemoveCategory(tab, name) {
  const dialogs = [];
  tab.context.showConfirmDialog = (options) => dialogs.push(options);
  const button = categoryRow(tab, name).descendants().find((node) => node.matches('.remove-category'));
  const handlers = button.handlers.filter((item) => item.events.includes('click'));
  assert.equal(handlers.length, 1, `the Remove button of ${name} has one click handler`);
  handlers[0].handler.call(button, {});
  return dialogs;
}

// A reply with categories and other sections changed, to check they are drawn.
function changedReply(categories) {
  return configReply({
    streamers: [{ username: 'bob', settings: {} }],
    categories,
    logging: { console_level: 'WARNING', file_level: 'INFO', daily_report: false, daily_report_time: '09:00' },
    history: { retention_days: 60, import_analytics: true, retention_max_days: 3650 },
    notifications: {
      telegram: { enabled: false, fields: { chat_id: 456, events: [] }, secrets: { token: false }, test_available: false },
    },
  });
}

function assertOtherSectionsDrawn(tab) {
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['bob']);
  assert.equal(tab.field('#console-log-level').value, 'WARNING');
  assert.equal(tab.field('#history-retention-days').value, '60');
  assert.equal(tab.field('[data-field="chat_id"]').value, '456');
  assert.deepEqual(tab.rowNames('source-settings-list', (row) => row.getAttribute('data-source-row')),
    ['streamers', 'followers', 'categories', 'badges', 'wildcard_categories']);
}

// The lists marked stale, by id, each checked to have its note just before it.
function staleLists(tab) {
  const noted = select([tab.root], '.config-stale-note').map((note) => {
    const siblings = note.parent.children;
    const list = siblings[siblings.indexOf(note) + 1];
    assert.equal(note.getAttribute('role'), 'status');
    assert.equal(note.textContent, 'This list could not be redrawn and may be out of date. Reload the page to see the current settings.');
    return list.id;
  });
  assert.deepEqual(select([tab.root], '.config-list-stale').map((list) => list.id), noted);
  return noted;
}

// The Remove button of the category row that shows name.
function removeCategoryButton(tab, name) {
  return categoryRow(tab, name).descendants().find((node) => node.matches('.remove-category'));
}

// The user drags the rows of #listId into the order of names; returns the
// requests it sent.
async function dragRows(tab, listId, names, nameOf) {
  const sentBefore = tab.sent.length;
  tab.drag(listId, names, nameOf);
  await tab.settle();
  return tab.sent.slice(sentBefore);
}

test('category rows that cannot be redrawn keep the old rows, marked stale', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess', 'Art'] }));
  const oldRows = tab.field('#configured-categories').children.slice();
  assert.equal(oldRows.length, 2);

  // Drawing the second new row throws, after the first one was drawn.
  const wrapped = Object.getPrototypeOf(tab.$('#config-panel'));
  const text = wrapped.text;
  const broken = new Error('category row broke');
  wrapped.text = function (...set) {
    if (set[0] === 'Broken') throw broken;
    return text.apply(this, set);
  };
  try {
    assert.throws(() => tab.context.renderWebConfig(changedReply(['Music', 'Broken'])), (error) => error === broken);
  } finally {
    wrapped.text = text;
  }

  // The old rows are back, the same elements, and none of the new ones.
  assert.deepEqual(tab.field('#configured-categories').children, oldRows);
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Chess', 'Art']);
  assertOtherSectionsDrawn(tab);
  // They are marked stale: a note says so, and they can't be removed or
  // dragged, not even by a click or a drag that gets through.
  assert.deepEqual(staleLists(tab), ['configured-categories']);
  assert.equal(tab.sortables['configured-categories'].disabled, true);
  assert.equal(removeCategoryButton(tab, 'Chess').disabled, true);
  assert.equal(removeCategoryButton(tab, 'Art').disabled, true);
  assert.equal(clickRemoveCategory(tab, 'Chess').length, 0);
  assert.deepEqual(await dragRows(tab, 'configured-categories', ['Art', 'Chess'], CATEGORY_ROW), []);

  // The next redraw draws the rows and clears the mark: their Remove
  // buttons work and they can be dragged.
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Music', 'Art'] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Music', 'Art']);
  assert.equal(oldRows.some((row) => tab.field('#configured-categories').children.includes(row)), false);
  assert.deepEqual(staleLists(tab), []);
  assert.equal(tab.sortables['configured-categories'].disabled, false);
  assert.equal(removeCategoryButton(tab, 'Music').disabled, false);
  assert.match(clickRemoveCategory(tab, 'Music')[0].message, /Remove Music /);
  assert.match(clickRemoveCategory(tab, 'Art')[0].message, /Remove Art /);
  const sent = await dragRows(tab, 'configured-categories', ['Art', 'Music'], CATEGORY_ROW);
  assert.equal(sent.length, 1);
  assert.deepEqual([...sent[0].payload.categories], ['Art', 'Music']);
  assert.equal(tab.errors.length, 0);
});

test('category rows keep the old rows when their Sortable cannot be created', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess'] }));
  const oldRows = tab.field('#configured-categories').children.slice();
  // As on a first draw: the Sortable is created now, and that throws.
  tab.context.configuredCategoriesSortable = null;
  const create = tab.context.Sortable.create;
  const broken = new Error('no Sortable');
  tab.context.Sortable.create = (container, options) => {
    if (container.id === 'configured-categories') throw broken;
    return create(container, options);
  };

  tab.context.loadWebConfig();
  await tab.answer(changedReply(['Art']));
  assert.deepEqual(tab.field('#configured-categories').children, oldRows);
  assertOtherSectionsDrawn(tab);
  // With no Sortable to disable, the rows are still marked stale.
  assert.equal(tab.context.configuredCategoriesSortable, null);
  assert.deepEqual(staleLists(tab), ['configured-categories']);
  assert.equal(removeCategoryButton(tab, 'Chess').disabled, true);
  assert.equal(clickRemoveCategory(tab, 'Chess').length, 0);
  // The failure is reported like any redraw error.
  assert.equal(tab.errors.length, 1);
  assert.equal(tab.errors[0][1], broken);
  assert.match(tab.messages[tab.messages.length - 1].message, /could not be fully redrawn/);

  // Once the Sortable can be created, the rows are drawn and can be dragged.
  tab.context.Sortable.create = create;
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Art', 'Music'] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Art', 'Music']);
  assert.notEqual(tab.context.configuredCategoriesSortable, null);
  assert.deepEqual(staleLists(tab), []);
  assert.equal(tab.sortables['configured-categories'].disabled, false);
  assert.match(clickRemoveCategory(tab, 'Music')[0].message, /Remove Music /);
  tab.drag('configured-categories', ['Music', 'Art'], CATEGORY_ROW);
  await tab.settle();
  assert.deepEqual([...tab.sent[tab.sent.length - 1].payload.categories], ['Music', 'Art']);
});

test('no categories after a failed category redraw shows the empty note', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess'] }));
  tab.context.configuredCategoriesSortable = null;
  const create = tab.context.Sortable.create;
  tab.context.Sortable.create = () => {
    throw new Error('no Sortable');
  };
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: [] }));
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Chess']);
  assert.deepEqual(staleLists(tab), ['configured-categories']);

  tab.context.Sortable.create = create;
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: [] }));
  const shown = tab.field('#configured-categories').children;
  assert.equal(shown.length, 1);
  assert.equal(shown[0].getAttribute('class'), 'config-empty');
  assert.equal(shown[0].textContent, 'No categories configured.');
  // The note was before the list, not in it, and is gone.
  assert.deepEqual(staleLists(tab), []);
});

// The row of #configured-streamers for username.
function streamerRow(tab, username) {
  const rows = tab.field('#configured-streamers').children.filter((row) => STREAMER_ROW(row) === username);
  assert.equal(rows.length, 1, username);
  return rows[0];
}

// The user clicks the Remove button of username's row; returns the dialogs it
// opened.
function clickRemoveStreamer(tab, username) {
  const dialogs = [];
  tab.context.showConfirmDialog = (options) => dialogs.push(options);
  const button = streamerRow(tab, username).descendants().find((node) => node.matches('.remove-streamer'));
  const handlers = button.handlers.filter((item) => item.events.includes('click'));
  assert.equal(handlers.length, 1, `the Remove button of ${username} has one click handler`);
  handlers[0].handler.call(button, {});
  return dialogs;
}

test('streamer rows that cannot be redrawn are marked stale until they are drawn', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: [{ username: 'alice', settings: { points_limit: 100 } }, { username: 'carol', settings: {} }],
  }));
  tab.change(STREAMER_POINTS, '250');
  const typedPoints = tab.field(STREAMER_POINTS);

  // Drawing the row of Broken throws, twice.
  const wrapped = Object.getPrototypeOf(tab.$('#config-panel'));
  const text = wrapped.text;
  wrapped.text = function (...set) {
    if (set[0] === 'Broken') throw new Error('streamer row broke');
    return text.apply(this, set);
  };
  const broken = changedReply([]);
  broken.streamers = [{ username: 'alice', settings: {} }, { username: 'Broken', settings: {} }];
  try {
    for (let round = 0; round < 2; round += 1) {
      tab.context.loadWebConfig();
      await tab.answer(broken);
      assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['alice', 'carol']);
      // One note, however often it fails.
      assert.deepEqual(staleLists(tab), ['configured-streamers']);
    }
  } finally {
    wrapped.text = text;
  }

  // The rows can't be removed or dragged; the user's edit stays editable,
  // and so does its Save button (config.py refuses a gone streamer's save).
  assert.equal(tab.sortables['configured-streamers'].disabled, true);
  ['alice', 'carol'].forEach((username) => {
    const remove = streamerRow(tab, username).descendants().find((node) => node.matches('.remove-streamer'));
    assert.equal(remove.disabled, true, username);
    const save = streamerRow(tab, username).descendants().find((node) => node.matches('.save-streamer-settings'));
    assert.equal(save.disabled, false, username);
  });
  assert.equal(clickRemoveStreamer(tab, 'carol').length, 0);
  assert.deepEqual(await dragRows(tab, 'configured-streamers', ['carol', 'alice'], STREAMER_ROW), []);
  assert.equal(tab.field(STREAMER_POINTS), typedPoints);
  assert.equal(typedPoints.disabled, false);
  assert.equal(typedPoints.value, '250');

  // The next redraw clears the mark.
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: [{ username: 'alice', settings: { points_limit: 100 } }, { username: 'dave', settings: {} }],
  }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['alice', 'dave']);
  assert.deepEqual(staleLists(tab), []);
  assert.equal(tab.sortables['configured-streamers'].disabled, false);
  assert.equal(tab.field(STREAMER_POINTS).value, '250');
  assert.match(clickRemoveStreamer(tab, 'dave')[0].message, /Remove dave /);
  const sent = await dragRows(tab, 'configured-streamers', ['dave', 'alice'], STREAMER_ROW);
  assert.equal(sent.length, 1);
  assert.deepEqual([...sent[0].payload.usernames], ['dave', 'alice']);
});

test('source and notification lists that cannot be redrawn are marked stale until they are drawn', async () => {
  const tab = await loadedTab();
  const switchState = tab.context.sourceSwitchState;
  const drawCard = tab.context.drawNotificationCard;
  tab.context.sourceSwitchState = () => {
    throw new Error('source row broke');
  };
  tab.context.drawNotificationCard = () => {
    throw new Error('notification card broke');
  };
  tab.context.loadWebConfig();
  await tab.answer(changedReply(['Art']));
  tab.context.sourceSwitchState = switchState;
  tab.context.drawNotificationCard = drawCard;

  // Only the two lists that threw are stale.
  assert.deepEqual(staleLists(tab), ['source-settings-list', 'notification-settings']);
  assert.equal(tab.sortables['source-settings-list'].disabled, true);
  assert.equal(tab.sortables['configured-streamers'].disabled, false);
  assert.equal(tab.sortables['configured-categories'].disabled, false);
  assert.equal(tab.field('[data-field="chat_id"]').value, '123');
  // A drag of the stale source list that gets through isn't kept as an edit.
  await dragRows(tab, 'source-settings-list', ['followers', 'streamers'], (row) => row.getAttribute('data-source-row'));
  assert.equal(tab.context.configEdits.isEdited('source-order'), false);

  tab.context.loadWebConfig();
  await tab.answer(changedReply(['Art']));
  assert.deepEqual(staleLists(tab), []);
  assert.equal(tab.sortables['source-settings-list'].disabled, false);
  assert.equal(tab.field('[data-field="chat_id"]').value, '456');
  await dragRows(tab, 'source-settings-list', ['followers', 'streamers'], (row) => row.getAttribute('data-source-row'));
  assert.equal(tab.context.configEdits.isEdited('source-order'), true);
});

test('a list drawn while another section throws is not left stale', async () => {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Chess'] }));
  // The categories are stale after a failed redraw.
  const drawCategories = tab.context.renderConfiguredCategories;
  tab.context.renderConfiguredCategories = () => {
    throw new Error('category rows broke');
  };
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Art'] }));
  tab.context.renderConfiguredCategories = drawCategories;
  assert.deepEqual(staleLists(tab), ['configured-categories']);

  // Next time the categories draw, but the streamers and the logging
  // section throw: the categories aren't stale any more, the streamers are,
  // and a section that isn't a list gets no note.
  const drawStreamers = tab.context.renderConfiguredStreamers;
  tab.context.renderConfiguredStreamers = () => {
    throw new Error('streamer rows broke');
  };
  tab.context.loadWebConfig();
  await tab.answer(configReply({ categories: ['Art'], logging: null }));
  tab.context.renderConfiguredStreamers = drawStreamers;
  assert.deepEqual(tab.rowNames('configured-categories', CATEGORY_ROW), ['Art']);
  assert.deepEqual(staleLists(tab), ['configured-streamers']);
  assert.equal(tab.sortables['configured-categories'].disabled, false);
  assert.equal(tab.sortables['configured-streamers'].disabled, true);
  assert.match(clickRemoveCategory(tab, 'Art')[0].message, /Remove Art /);
  assert.equal(clickRemoveStreamer(tab, 'alice').length, 0);
});
