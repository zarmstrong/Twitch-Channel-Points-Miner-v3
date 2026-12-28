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
// The form fields streamer_settings.js reads, for the fake dialog.
const STREAMER_SETTING_FORM_FIELDS = require(path.join(assets, 'streamer_settings.js'))
  .STREAMER_SETTING_FORM.flatMap((setting) => setting.fields);
const configEditsSource = fs.readFileSync(path.join(assets, 'config_edits.js'), 'utf8');
const historySettingsSource = fs.readFileSync(path.join(assets, 'history_settings.js'), 'utf8');
const sourceSettingsSource = fs.readFileSync(path.join(assets, 'source_settings.js'), 'utf8');
const streamerSettingsSource = fs.readFileSync(path.join(assets, 'streamer_settings.js'), 'utf8');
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

  // A number box with text that isn't a number reads as '' but reports it.
  get validity() {
    const number = this.getAttribute('type') === 'number';
    return { badInput: number && this.display !== '' && !VALID_NUMBER.test(this.display) };
  }

  set value(text) {
    // A text box drops line breaks, as a browser's does.
    const textBox = this.tag === 'input' && [null, 'text'].includes(this.getAttribute('type'));
    this.display = textBox ? String(text).replace(/[\r\n]/g, '') : String(text);
    this.valueWrites += 1;
    // As in a browser, an option's value is its value attribute.
    if (this.tag === 'option') this.attrs.set('value', this.display);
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

    first() {
      return new Wrapped(this.nodes.slice(0, 1));
    }

    is(selector) {
      return this.nodes.some((node) => node.matches(selector));
    }

    focus() {
      if (this.nodes.length) this.nodes[0].focus();
      return this;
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
    // $(document): its handlers go on the page's root.
    if (focusOn.page && arg === focusOn.page) return new Wrapped([root]);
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
        checkbox('wildcard-quests'),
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
    confirmDialogPage(),
    streamerSettingsDialogPage(),
    element('div', { id: 'toast-container' }),
  ]);
}

// The in-page confirmation dialog of assets/charts.html (#confirm-modal),
// which comes before the Configure dialog there.
function confirmDialogPage() {
  return element('div', { id: 'confirm-modal', class: 'analytics-modal', 'aria-hidden': 'true' }, [
    element('div', { class: 'analytics-modal-card' }, [
      element('h2', { id: 'confirm-modal-title' }),
      element('p', { id: 'confirm-modal-message' }),
      element('button', { id: 'confirm-modal-cancel', type: 'button' }),
      element('button', { id: 'confirm-modal-confirm', type: 'button' }),
    ]),
  ]);
}

// The Configure dialog of assets/charts.html: a field for each name
// streamer_settings.js reads.
function streamerSettingsDialogPage() {
  const checkboxes = new Set([
    'favorite', 'watch_streak', 'streak_only', 'claim_drops', 'claim_moments', 'follow_raid',
    'community_goals', 'gift_sub_thanks', 'make_predictions', 'filter_enabled', 'no_points_limit',
  ]);
  const selects = new Set(['chat', 'bet_strategy', 'bet_stealth_mode', 'bet_delay_mode', 'filter_by', 'filter_where']);
  const numbers = new Set([
    'streak_only_minutes', 'points_limit', 'bet_percentage', 'bet_percentage_gap', 'bet_max_points',
    'bet_minimum_points', 'bet_delay', 'filter_value',
  ]);
  const names = [...new Set(STREAMER_SETTING_FORM_FIELDS)];
  const fields = names.map((name) => {
    if (selects.has(name)) return element('select', { name });
    if (checkboxes.has(name)) return element('input', { name, type: 'checkbox' });
    const placeholders = { streak_only_minutes: 'Default (about 10)' };
    return element('input', {
      name,
      type: numbers.has(name) ? 'number' : 'text',
      ...(placeholders[name] ? { placeholder: placeholders[name] } : {}),
    });
  });
  return element('div', { id: 'streamer-settings-modal', class: 'analytics-modal', 'aria-hidden': 'true' }, [
    element('form', { id: 'streamer-settings-form', tabindex: '-1' }, [
      element('span', { id: 'streamer-settings-username' }),
      element('button', { id: 'streamer-settings-close', type: 'button' }),
      element('p', { id: 'streamer-settings-locked' }),
      element('span', { id: 'streamer-settings-points-limit-note' }),
      ...fields,
      element('span', { id: 'streamer-settings-delay-label' }),
      element('span', { id: 'streamer-settings-filter-locked' }),
      element('span', { id: 'streamer-settings-filter-unknown' }),
      element('p', { id: 'streamer-settings-error' }),
      element('button', { id: 'streamer-settings-cancel', type: 'button' }),
      element('button', { id: 'streamer-settings-save', type: 'submit' }),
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
    wildcard_quests: false,
    wildcard_quests_editable: true,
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
  'streamerKey',
  'duplicateStreamerKey',
  'duplicateStreamerMessage',
  'shownDuplicateStreamer',
  'renderHistorySettings',
  'renderNotificationSettings',
  'drawNotificationCard',
  'showNotificationEnabled',
  'buildNotificationField',
  'reportConfigRenderError',
  'reportConfigOutcomeUnknown',
  'createLostConfigSaveNotice',
  'loadWebConfig',
  'reportConfigLoad',
  'configWriteOutcomeMessage',
  'reportConfigWriteOutcome',
  'addWebConfigValue',
  'updateWebConfig',
  'saveCategorySettings',
  'saveLoggingSettings',
  'setupConfirmDialog',
  'keepConfirmDialogFocus',
  'showConfirmDialog',
  'closeConfirmDialog',
  'cancelConfirmDialog',
  'setupStreamerSettingsDialog',
  'streamerRows',
  'streamerSettingsAccess',
  'openStreamerSettings',
  'cancelStreamerSettings',
  'closeStreamerSettings',
  'streamerSettingsFields',
  'streamerInheritedLabel',
  'writeStreamerSettingsForm',
  'readStreamerSettingsForm',
  'showStreamerSettingsControls',
  'showStreamerSettingsError',
  'showStreamerSettingsBusy',
  'keepStreamerSettingsFocus',
  'saveStreamerSettingsDialog',
  'reportLostStreamerSettingsSave',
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
        request.headers = options.headers || {};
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
    // Like the real one, returns the toast's dismiss function: a dismissed
    // toast is marked dismissed.
    showConfigMessage: (message, isError) => {
      const entry = { message, isError };
      messages.push(entry);
      return () => {
        entry.dismissed = true;
      };
    },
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
    loadedHistorySettings: null,
  });
  // The page loads these before script.js, so their globals are the page's.
  vm.runInContext(configEditsSource, context);
  vm.runInContext(historySettingsSource, context);
  vm.runInContext(sourceSettingsSource, context);
  vm.runInContext(streamerSettingsSource, context);
  vm.runInContext([
    scriptStatement('var configLoaded = false;', '\n'),
    scriptStatement('var webConfigState = null;', '\n'),
    scriptStatement('var configEdits = createConfigEdits();', '\n'),
    scriptStatement('var pendingOrders = createPendingOrders();', '\n'),
    scriptStatement('var configuredStreamersSortable = null;', '\n'),
    scriptStatement('var configuredCategoriesSortable = null;', '\n'),
    scriptStatement('var sourceSettingsSortable = null;', '\n'),
    scriptStatement('var confirmDialogCallback = null;', '\n'),
    scriptStatement('var confirmDialogCancel = null;', '\n'),
    scriptStatement('var confirmDialogLayer = null;', '\n'),
    scriptStatement('var streamerSettingsDialog = null;', '\n'),
    scriptStatement('var STREAMER_SETTING_UNKNOWN', '\n'),
    scriptStatement('var SOURCE_LABELS = {', '\n};\n'),
    scriptStatement('var CONFIG_REQUEST_TIMEOUT_MS', '\n'),
    scriptStatement('var configRequests = createConfigRequests({', '\n});\n'),
    ...TAB_FUNCTIONS.map(scriptFunction),
  ].join('\n'), context);
  // The page's edit handler and the startup-only switch's, as script.js
  // registers them.
  vm.runInContext(scriptStatement("$('#config-panel').on('input change'", '\n    });\n'), context);
  vm.runInContext(scriptStatement("$('#config-panel').on('change', '[data-notification-enabled]'", '\n    });\n'), context);
  vm.runInContext(scriptStatement("$('#update-check-startup-only').change(toggleUpdateInterval);", '\n'), context);
  vm.runInContext(scriptStatement('setupConfirmDialog();', '\n'), context);
  vm.runInContext(scriptStatement('setupStreamerSettingsDialog();', '\n'), context);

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
    // The toasts still shown, as { message, isError }.
    visible: () => messages.filter((item) => !item.dismissed).map(({ message, isError }) => ({ message, isError })),
    $: context.$,
    field: (selector) => {
      const nodes = select([root], selector);
      assert.equal(nodes.length, 1, selector);
      return nodes[0];
    },
    // The user changes a field: its value, then the input event.
    change(selector, value) {
      const node = tab.field(selector);
      // As in a browser, a click on a checkbox ends its indeterminate state.
      if (typeof value === 'boolean') Object.assign(node.props, { checked: value, indeterminate: false });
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

const ALICE_ROW = '.config-streamer[data-username="alice"]';
const CHAT_ID = '.notification-config[data-provider="telegram"] [data-field="chat_id"]';

// The reload sent straight after a save that got no answer: it names that
// save's request id, so the miner can say what became of it.
async function expectOutcomeReload(tab) {
  await tab.settle();
  const reload = tab.sent[tab.sent.length - 1];
  const save = tab.sent[tab.sent.length - 2];
  assert.equal(reload.payload, null);
  assert.notEqual(save.payload, null);
  const requestId = save.headers['X-Config-Request-Id'];
  assert.match(requestId, /^[A-Za-z0-9_-]{8,64}$/);
  assert.equal(reload.url, `/config?request_id=${requestId}`);
  return requestId;
}

const TOKEN = '.notification-config[data-provider="telegram"] [data-field="token"]';

test('the tab is drawn from config.py', async () => {
  const tab = await loadedTab();
  assert.equal(tab.field('#console-log-level').value, 'INFO');
  assert.equal(tab.field('#category-limit').value, '10');
  assert.equal(select([tab.root], `${ALICE_ROW} .configure-streamer`).length, 1);
  assert.equal(tab.field('#history-retention-days').value, '30');
  assert.equal(tab.field(TOKEN).value, '');
});

test('saving one section keeps the unsaved edits of the others', async () => {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.change(CHAT_ID, '1e');
  tab.change(TOKEN, 'typed-secret');
  tab.change('#history-retention-days', '77');
  tab.change('#category-limit', '42');
  const typedToken = tab.field(TOKEN);
  const typedChatId = tab.field(CHAT_ID);
  const typedChatIdWrites = typedChatId.valueWrites;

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
  assert.equal(tab.field(CHAT_ID), typedChatId);
  // The unfinished number shows as typed: nothing wrote the box's value.
  assert.equal(typedChatId.display, '1e');
  assert.equal(typedChatId.value, '');
  assert.equal(typedChatId.valueWrites, typedChatIdWrites);
  assert.equal(tab.field(TOKEN), typedToken);
  assert.equal(typedToken.value, 'typed-secret');
  assert.equal(typedToken.getAttribute('placeholder'), 'Configured — leave blank to keep');
  assert.equal(tab.field('#history-retention-days').value, '77');
  // Fields nobody edited show config.py's new values.
  assert.equal(tab.field('#file-log-level').value, 'INFO');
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
  // config.py did get carol: the reload shows her.
  await expectOutcomeReload(tab);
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
  await expectOutcomeReload(tab);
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

const DIALOG = '#streamer-settings-modal';

// Alice's settings as GET /config gives them: her entry's and the inherited.
function aliceSettings(changes = {}, betChanges = {}) {
  return {
    favorite: false,
    make_predictions: true,
    follow_raid: true,
    claim_drops: true,
    claim_moments: true,
    watch_streak: true,
    community_goals: false,
    chat: 'ONLINE',
    gift_sub_thanks: false,
    gift_sub_message: 'Thanks for the sub!',
    points_limit: 100,
    streak_only: 15,
    bet: {
      strategy: 'HIGH_ODDS',
      percentage: 5,
      percentage_gap: 20,
      max_points: 50000,
      minimum_points: 0,
      stealth_mode: false,
      delay_mode: 'FROM_END',
      delay: 6,
      filter_condition: null,
      ...betChanges,
    },
    ...changes,
  };
}

function aliceReply(changes = {}, betChanges = {}, extra = {}) {
  return configReply({ streamers: [{ username: 'alice', settings: aliceSettings(changes, betChanges) }], ...extra });
}

async function dialogTab(reply = aliceReply()) {
  const tab = configTab();
  tab.context.loadWebConfig();
  await tab.answer(reply);
  return tab;
}

const dialogField = (tab, name) => tab.field(`#streamer-settings-form [name="${name}"]`);
const dialogOpen = (tab) => tab.$(DIALOG).hasClass('is-active');
const CONFIRM = '#confirm-modal';
const confirmOpen = (tab) => tab.$(CONFIRM).hasClass('is-active');

// The user presses Escape anywhere on the page.
function pressEscape(tab) {
  tab.root.handlers.filter((item) => item.events.includes('keydown'))
    .forEach((item) => item.handler.call(tab.root, { key: 'Escape', preventDefault() {} }));
}

// The user clicks the confirmation dialog's backdrop.
function clickConfirmBackdrop(tab) {
  const modal = tab.field(CONFIRM);
  modal.handlers.filter((item) => item.events.includes('click'))
    .forEach((item) => item.handler.call(modal, { target: modal }));
}

// The user changes a dialog field; the form's change handler runs.
function setDialogField(tab, name, value) {
  const node = dialogField(tab, name);
  if (typeof value === 'boolean') Object.assign(node.props, { checked: value, indeterminate: false });
  else node.value = value;
  const form = tab.field('#streamer-settings-form');
  form.handlers
    .filter((item) => item.events.includes('change') && node.matches(item.selector))
    .forEach((item) => item.handler.call(node, {}));
}

function submitDialog(tab) {
  const form = tab.field('#streamer-settings-form');
  const handlers = form.handlers.filter((item) => item.events.includes('submit'));
  assert.equal(handlers.length, 1);
  let prevented = false;
  handlers[0].handler.call(form, { preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
}

test('Configure opens the streamer\'s settings in a dialog that only its buttons close', async () => {
  const tab = await dialogTab();
  assert.equal(dialogOpen(tab), false);
  const opener = tab.field(`${ALICE_ROW} .configure-streamer`);
  tab.click(`${ALICE_ROW} .configure-streamer`);

  assert.equal(dialogOpen(tab), true);
  assert.equal(tab.field(DIALOG).getAttribute('aria-hidden'), 'false');
  assert.equal(tab.field('#streamer-settings-username').textContent, 'alice');
  assert.equal(dialogField(tab, 'points_limit').value, '100');
  assert.equal(dialogField(tab, 'streak_only').props.checked, true);
  assert.equal(dialogField(tab, 'streak_only_minutes').value, '15');
  assert.equal(dialogField(tab, 'streak_only_minutes').props.disabled, false);
  assert.equal(dialogField(tab, 'bet_strategy').value, 'HIGH_ODDS');
  assert.equal(dialogField(tab, 'gift_sub_message').value, 'Thanks for the sub!');
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, false);
  assert.equal(dialogField(tab, 'filter_value').props.disabled, true);
  assert.equal(tab.field('#streamer-settings-delay-label').textContent, 'Delay (seconds)');
  assert.ok(tab.field('#streamer-settings-form').contains(tab.context.document.activeElement));

  // A click on the backdrop does nothing, and Escape doesn't close it.
  const modal = tab.field(DIALOG);
  assert.ok(modal.handlers.every((item) => !item.events.includes('click')));
  modal.handlers.filter((item) => item.events.includes('keydown'))
    .forEach((item) => item.handler.call(modal, { key: 'Escape', preventDefault() {} }));
  assert.equal(dialogOpen(tab), true);

  setDialogField(tab, 'points_limit', '999');
  tab.click('#streamer-settings-cancel');
  // The user agrees to discard the change.
  assert.equal(confirmOpen(tab), true);
  tab.click('#confirm-modal-confirm');
  assert.equal(confirmOpen(tab), false);
  assert.equal(dialogOpen(tab), false);
  assert.equal(modal.getAttribute('aria-hidden'), 'true');
  assert.equal(tab.context.document.activeElement, opener);
  assert.equal(tab.sent.length, 1);

  // Closed without saving: it opens with config.py's settings again.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'points_limit').value, '100');
  tab.click('#streamer-settings-close');
  assert.equal(dialogOpen(tab), false);
});

test('a dialog save sends only the changed settings and closes once config.py has them', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'points_limit', '250');
  setDialogField(tab, 'favorite', true);
  setDialogField(tab, 'bet_percentage', '10');
  setDialogField(tab, 'filter_enabled', true);
  assert.equal(dialogField(tab, 'filter_value').props.disabled, false);
  setDialogField(tab, 'filter_by', 'ODDS');
  setDialogField(tab, 'filter_where', 'GTE');
  setDialogField(tab, 'filter_value', '1.5');
  // Changed and changed back: not sent.
  setDialogField(tab, 'chat', 'NEVER');
  setDialogField(tab, 'chat', 'ONLINE');
  submitDialog(tab);
  await tab.settle();

  assert.deepEqual(tab.sent[1].payload, {
    action: 'update_streamer',
    username: 'alice',
    settings: {
      favorite: true,
      points_limit: 250,
      bet: { percentage: 10, filter_condition: { by: 'ODDS', where: 'GTE', value: 1.5 } },
    },
  });
  // While it is out, the dialog can't change or close.
  assert.equal(tab.field('#streamer-settings-save').props.disabled, true);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, true);
  tab.click('#streamer-settings-cancel');
  assert.equal(dialogOpen(tab), true);

  await tab.answer(aliceReply({ favorite: true, points_limit: 250 }, {
    percentage: 10,
    filter_condition: { by: 'ODDS', where: 'GTE', value: 1.5 },
  }));
  assert.equal(dialogOpen(tab), false);
  assert.deepEqual(tab.messages, [{ message: 'alice settings were saved. Restart the miner to apply them.', isError: false }]);
  // The row was redrawn: its new button has the focus.
  assert.equal(tab.context.document.activeElement, tab.field(`${ALICE_ROW} .configure-streamer`));

  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'points_limit').value, '250');
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, true);
  assert.equal(dialogField(tab, 'filter_value').value, '1.5');
  assert.equal(dialogField(tab, 'bet_percentage').value, '10');
});

test('a refused dialog save keeps the dialog open with what the user entered', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'gift_sub_message', 'Thanks {gifter}!');
  submitDialog(tab);
  await tab.fail({ status: 400, responseJSON: { error: 'The settings for alice in config.py aren\'t written as StreamerSettings(...)' } });

  assert.equal(dialogOpen(tab), true);
  assert.equal(tab.field('#streamer-settings-error').props.hidden, false);
  assert.match(tab.field('#streamer-settings-error').textContent, /aren't written as StreamerSettings/);
  assert.equal(dialogField(tab, 'gift_sub_message').value, 'Thanks {gifter}!');
  assert.equal(dialogField(tab, 'gift_sub_message').props.disabled, false);
  assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
  // The tab reloads behind it; the dialog keeps what the user entered.
  assert.equal(tab.sent[2].payload, null);
  await tab.answer(aliceReply());
  assert.equal(dialogOpen(tab), true);
  assert.equal(dialogField(tab, 'gift_sub_message').value, 'Thanks {gifter}!');
  tab.click('#streamer-settings-close');
  tab.click('#confirm-modal-confirm');
  assert.equal(dialogOpen(tab), false);
});

// The dialog is busy: no field, Save or Close can be used.
function assertDialogBusy(tab) {
  ['follow_raid', 'points_limit', 'favorite'].forEach((name) => assert.equal(dialogField(tab, name).props.disabled, true, name));
  ['#streamer-settings-save', '#streamer-settings-close', '#streamer-settings-cancel']
    .forEach((selector) => assert.equal(tab.field(selector).props.disabled, true, selector));
}

// A dialog save that got no answer, then the reload naming it. changes are
// the dialog fields the save sends.
async function lostDialogSave(changes = { follow_raid: false }) {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  Object.entries(changes).forEach(([name, value]) => setDialogField(tab, name, value));
  submitDialog(tab);
  await tab.settle();
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  const requestId = await expectOutcomeReload(tab);
  return { tab, requestId };
}

test('a dialog save with no answer keeps the dialog busy until the reload says what became of it', async () => {
  const { tab } = await lostDialogSave();
  assert.equal(dialogOpen(tab), true);
  assert.match(tab.field('#streamer-settings-error').textContent,
    /The miner did not answer\. Checking whether the settings were saved\.\.\./);
  assertDialogBusy(tab);
  // Neither Close nor Save does anything meanwhile.
  const sent = tab.sent.length;
  tab.click('#streamer-settings-close');
  tab.click('#streamer-settings-cancel');
  assert.equal(confirmOpen(tab), false);
  assert.equal(dialogOpen(tab), true);
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);

  // The miner can't tell: the dialog says it may have been saved, and can
  // be used again.
  await tab.answer(aliceReply());
  assert.equal(dialogOpen(tab), true);
  assert.match(tab.field('#streamer-settings-error').textContent, /may or may not have been saved/);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, false);
  assert.equal(dialogField(tab, 'follow_raid').props.checked, false);
  assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
  assert.equal(tab.field('#streamer-settings-close').props.disabled, false);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-save'));
  assert.deepEqual(tab.messages.filter((item) => item.isError), []);
});

test('a dialog save whose reload fails too can be used again', async () => {
  const { tab } = await lostDialogSave();
  await tab.fail({ status: 0, statusText: 'error' });
  assert.equal(dialogOpen(tab), true);
  assert.match(tab.field('#streamer-settings-error').textContent, /may or may not have been saved/);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, false);
  assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
});

test('a dialog save the reload reports applied closes the dialog and says it was saved', async () => {
  const { tab, requestId } = await lostDialogSave();
  const events = [];
  tab.context.window.dispatchEvent = (event) => events.push(event);
  await tab.answer(aliceReply({ follow_raid: false }, {}, { request: { id: requestId, status: 'applied', error: null } }));
  assert.equal(dialogOpen(tab), false);
  assert.equal(events.length, 1);
  const last = tab.messages[tab.messages.length - 1];
  assert.equal(last.isError, false);
  assert.match(last.message, /alice settings were saved after all/);
  // Only that toast: the dialog's own report replaces the generic one.
  assert.equal(tab.messages.filter((item) => /saved after all/.test(item.message)).length, 1);
});

test('a dialog can\'t be edited or saved again until a lost save\'s outcome is known', async () => {
  // A retry made while the reload waited was read against what the dialog
  // opened with, so a setting set back to that was dropped.
  const { tab, requestId } = await lostDialogSave();
  assertDialogBusy(tab);
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  await tab.answer(aliceReply({ follow_raid: false }, {}, { request: { id: requestId, status: 'applied', error: null } }));
  assert.equal(dialogOpen(tab), false);
  assert.equal(tab.sent.length, sent);

  // Opened again, the dialog reads its changes against config.py now.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'follow_raid').props.checked, false);
  setDialogField(tab, 'follow_raid', true);
  setDialogField(tab, 'points_limit', '300');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload,
    { action: 'update_streamer', username: 'alice', settings: { follow_raid: true, points_limit: 300 } });
});

test('a lost dialog save the reload reports cancelled keeps what the user entered, and Save sends it again', async () => {
  const { tab, requestId } = await lostDialogSave({ follow_raid: false, points_limit: '300' });
  assertDialogBusy(tab);
  await tab.answer(aliceReply({}, {}, { request: { id: requestId, status: 'cancelled', error: null } }));
  assert.equal(dialogOpen(tab), true);
  assert.match(tab.field('#streamer-settings-error').textContent, /did not receive the change in time, so it was not saved/);
  assert.deepEqual(tab.messages.filter((item) => item.isError), []);
  assert.equal(dialogField(tab, 'follow_raid').props.checked, false);
  assert.equal(dialogField(tab, 'points_limit').value, '300');
  assert.equal(dialogField(tab, 'points_limit').props.disabled, false);

  // config.py still has follow_raid=True and points_limit=100: both are sent.
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload,
    { action: 'update_streamer', username: 'alice', settings: { follow_raid: false, points_limit: 300 } });
  await tab.answer(aliceReply({ follow_raid: false, points_limit: 300 }));
  assert.equal(dialogOpen(tab), false);
});

test('a setting set back after a cancelled lost save is not sent', async () => {
  const { tab, requestId } = await lostDialogSave({ follow_raid: false, points_limit: '300' });
  await tab.answer(aliceReply({}, {}, { request: { id: requestId, status: 'cancelled', error: null } }));
  // config.py kept follow_raid=True: setting it back is no change.
  setDialogField(tab, 'follow_raid', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload,
    { action: 'update_streamer', username: 'alice', settings: { points_limit: 300 } });
});

for (const status of ['refused', 'failed']) {
  test(`a lost dialog save the reload reports ${status} shows why in the dialog`, async () => {
    const { tab, requestId } = await lostDialogSave();
    await tab.answer(aliceReply({}, {}, { request: { id: requestId, status, error: 'alice is listed more than once.' } }));
    assert.equal(dialogOpen(tab), true);
    assert.equal(tab.field('#streamer-settings-error').textContent, 'alice is listed more than once.');
    assert.deepEqual(tab.messages.filter((item) => item.isError), []);
    assert.equal(dialogField(tab, 'follow_raid').props.checked, false);
    assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
  });
}

test('a setting the lost save filled in opens as known once that save is applied', async () => {
  const tab = await dialogTab(aliceReply({}, {}, {
    streamers: [{ username: 'alice', settings: aliceSettings(), unknown: ['bet.filter_condition'], locked: [] }],
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'filter_enabled').props.indeterminate, true);
  setDialogField(tab, 'filter_enabled', true);
  setDialogField(tab, 'filter_by', 'ODDS');
  setDialogField(tab, 'filter_where', 'GTE');
  setDialogField(tab, 'filter_value', '1.5');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload.settings,
    { bet: { filter_condition: { by: 'ODDS', where: 'GTE', value: 1.5 } } });
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  const requestId = await expectOutcomeReload(tab);
  assertDialogBusy(tab);
  const filter = { by: 'ODDS', where: 'GTE', value: 1.5 };
  await tab.answer(configReply({
    streamers: [{ username: 'alice', settings: aliceSettings({}, { filter_condition: filter }), unknown: [], locked: [] }],
    request: { id: requestId, status: 'applied', error: null },
  }));
  assert.equal(dialogOpen(tab), false);

  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'filter_enabled').props.indeterminate, false);
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, true);
  setDialogField(tab, 'filter_value', '2');
  submitDialog(tab);
  await tab.settle();
  // config.py holds the saved filter now: only the part changed since is sent.
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload.settings, { bet: { filter_condition: { value: 2 } } });
});

// The tab's requests, replaced by one save the test answers itself: the
// lost save's result and the reload's report then come in the order the
// test picks.
function heldDialogSave(tab) {
  const held = {};
  tab.context.configRequests = {
    save(payload, keys, options) {
      held.payload = payload;
      held.reloaded = options.reloaded;
      return new Promise((resolve) => { held.resolve = resolve; });
    },
  };
  return held;
}

const LOST = { status: 0, statusText: 'timeout' };

for (const [order, status, closes] of [
  ['before', 'applied', true],
  ['before', 'cancelled', false],
  ['before', null, false],
  ['after', 'applied', true],
  ['after', 'cancelled', false],
  ['after', null, false],
]) {
  test(`a lost dialog save whose reload reports ${status || 'nothing'} ${order} the save's result never stays busy`, async () => {
    const tab = await dialogTab();
    tab.click(`${ALICE_ROW} .configure-streamer`);
    setDialogField(tab, 'follow_raid', false);
    const held = heldDialogSave(tab);
    submitDialog(tab);
    assertDialogBusy(tab);
    const reload = status
      ? { ok: true, config: {}, request: { id: 'abcdefgh', status, error: null } }
      : { ok: false, error: LOST };
    if (order === 'before') {
      held.reloaded(reload, LOST);
      assertDialogBusy(tab);
      held.resolve({ ok: false, error: LOST });
      await tab.settle();
    } else {
      held.resolve({ ok: false, error: LOST });
      await tab.settle();
      assertDialogBusy(tab);
      held.reloaded(reload, LOST);
    }
    assert.equal(dialogOpen(tab), !closes);
    // The dialog reports it: no error toast, not even for a failed reload.
    assert.deepEqual(tab.messages.filter((item) => item.isError), []);
    if (closes) {
      assert.match(tab.messages[tab.messages.length - 1].message, /alice settings were saved after all/);
    } else {
      assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
      assert.equal(dialogField(tab, 'points_limit').props.disabled, false);
      assert.doesNotMatch(tab.field('#streamer-settings-error').textContent, /Checking/);
    }
  });
}

test('the reload after a refused dialog save leaves the dialog as the refusal left it', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'follow_raid', false);
  const held = heldDialogSave(tab);
  submitDialog(tab);
  const refusal = { status: 400, responseJSON: { error: 'Refused.' } };
  held.resolve({ ok: false, error: refusal });
  await tab.settle();
  assert.equal(tab.field('#streamer-settings-error').textContent, 'Refused.');
  held.reloaded({ ok: true, config: {} }, refusal);
  assert.equal(dialogOpen(tab), true);
  assert.equal(tab.field('#streamer-settings-error').textContent, 'Refused.');
  assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
});

test('each save is sent with a new request id, and a load with none', async () => {
  const tab = await loadedTab();
  assert.equal(tab.sent[0].url, '/config');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  const ids = [tab.sent[1], tab.sent[2]].map((request) => request.headers['X-Config-Request-Id']);
  ids.forEach((id) => assert.match(id, /^[A-Za-z0-9_-]{8,64}$/));
  assert.notEqual(ids[0], ids[1]);
});

test('a refused save reloads without a request id', async () => {
  const tab = await loadedTab();
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.fail({ status: 400, responseJSON: { error: 'No.' } });
  assert.equal(tab.sent[2].payload, null);
  assert.equal(tab.sent[2].url, '/config');
});

// A logging save that got no answer, and the reload naming it.
async function lostLoggingSave() {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.settle();
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  assert.match(tab.messages[0].message, /may or may not have been saved/);
  const requestId = await expectOutcomeReload(tab);
  return { tab, requestId };
}

const ERROR_LOGGING = { console_level: 'ERROR', file_level: 'DEBUG', daily_report: false, daily_report_time: '09:00' };

test('a lost save the reload reports applied counts as saved', async () => {
  const { tab, requestId } = await lostLoggingSave();
  const events = [];
  tab.context.window.dispatchEvent = (event) => events.push(event);
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);
  await tab.answer(configReply({ logging: ERROR_LOGGING, request: { id: requestId, status: 'applied', error: null } }));
  assert.equal(tab.context.configEdits.isEdited('console-log-level'), false);
  assert.equal(events.length, 1);
  assert.deepEqual(tab.messages[1], { message: 'The miner\'s answer was lost, but the change was saved after all.', isError: false });
  // The outcome isn't drawn as a setting.
  assert.equal(tab.context.webConfigState.request, undefined);
});

for (const [status, error, expected] of [
  ['cancelled', null, 'The miner did not receive the change in time, so it was not saved. You can try again.'],
  ['refused', 'The update interval must be a number.', 'The update interval must be a number.'],
  ['failed', 'Unable to access configuration.', 'Unable to access configuration.'],
]) {
  test(`a lost save the reload reports ${status} says so and keeps the edit`, async () => {
    const { tab, requestId } = await lostLoggingSave();
    await tab.answer(configReply({ request: { id: requestId, status, error } }));
    assert.deepEqual(tab.messages.slice(1), [{ message: expected, isError: true }]);
    assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);
    assert.equal(tab.field('#console-log-level').value, 'ERROR');
  });
}

for (const [name, extra] of [
  ['the miner could not tell', { request: { id: 'other', status: 'unknown', error: null } }],
  ['no outcome', {}],
]) {
  test(`a lost save whose reload has ${name} keeps the may-or-may-not message`, async () => {
    const { tab, requestId } = await lostLoggingSave();
    const reply = { ...extra };
    if (reply.request) reply.request = { ...reply.request, id: requestId };
    await tab.answer(configReply(reply));
    assert.equal(tab.messages.length, 1);
    assert.deepEqual(tab.visible(), [{ message: MAY_OR_MAY_NOT, isError: true }]);
    assert.equal(tab.context.configEdits.isEdited('console-log-level'), true);
  });
}

const MAY_OR_MAY_NOT = 'The miner did not answer, so the change may or may not have been saved. Reloading the configuration: check it before trying again.';

// The tab's saves, replaced by ones the test answers itself, in the order
// they are made: a save's result and its reload's report then come in the
// order the test picks.
function heldSaves(tab) {
  const saves = [];
  tab.context.configRequests = {
    save(payload, keys, options) {
      const held = { payload, reloaded: options && options.reloaded };
      saves.push(held);
      return new Promise((resolve) => { held.resolve = resolve; });
    },
  };
  return saves;
}

// Saves a toast reports on: an added streamer, and a section.
const TOAST_SAVES = {
  add(tab) {
    tab.field('#new-streamer').value = 'carol';
    tab.context.addWebConfigValue('streamers', tab.$('#new-streamer'));
  },
  logging(tab) {
    tab.change('#console-log-level', 'ERROR');
    tab.submit('logging-settings-form', 'saveLoggingSettings');
  },
};

const LOST_OUTCOMES = [
  ['applied', null, { message: 'The miner\'s answer was lost, but the change was saved after all.', isError: false }],
  ['cancelled', null, { message: 'The miner did not receive the change in time, so it was not saved. You can try again.', isError: true }],
  ['refused', 'The update interval must be a number.', { message: 'The update interval must be a number.', isError: true }],
  ['failed', 'Unable to access configuration.', { message: 'Unable to access configuration.', isError: true }],
];

for (const [kind, makeSave] of Object.entries(TOAST_SAVES)) {
  for (const [status, error, expected] of LOST_OUTCOMES) {
    test(`a lost ${kind} save the reload reports ${status} leaves only that toast`, async () => {
      const tab = await loadedTab();
      makeSave(tab);
      await tab.settle();
      tab.timers[tab.timers.length - 1].callback();
      await tab.settle();
      assert.deepEqual(tab.visible(), [{ message: MAY_OR_MAY_NOT, isError: true }]);
      const requestId = await expectOutcomeReload(tab);
      await tab.answer(configReply({ request: { id: requestId, status, error } }));
      assert.deepEqual(tab.visible(), [expected]);
      // The may-or-may-not toast was shown, then dismissed.
      assert.equal(tab.messages[0].message, MAY_OR_MAY_NOT);
      assert.equal(tab.messages[0].dismissed, true);
    });

    for (const order of ['after', 'before']) {
      test(`a lost ${kind} save whose reload reports ${status} ${order} its result shows only that toast`, async () => {
        const tab = await loadedTab();
        const saves = heldSaves(tab);
        makeSave(tab);
        assert.equal(saves.length, 1);
        assert.equal(typeof saves[0].reloaded, 'function');
        const reload = { ok: true, config: {}, request: { id: 'abcdefgh', status, error } };
        if (order === 'after') {
          saves[0].resolve({ ok: false, error: LOST });
          await tab.settle();
          assert.deepEqual(tab.visible(), [{ message: MAY_OR_MAY_NOT, isError: true }]);
          saves[0].reloaded(reload, LOST);
        } else {
          saves[0].reloaded(reload, LOST);
          saves[0].resolve({ ok: false, error: LOST });
          await tab.settle();
          // Never shown: the outcome was already known.
          assert.equal(tab.messages.some((item) => item.message === MAY_OR_MAY_NOT), false);
        }
        assert.deepEqual(tab.visible(), [expected]);
      });
    }
  }

  for (const order of ['after', 'before']) {
    test(`a lost ${kind} save whose reload reports unknown ${order} its result keeps the may-or-may-not toast`, async () => {
      const tab = await loadedTab();
      const saves = heldSaves(tab);
      makeSave(tab);
      const reload = { ok: true, config: {}, request: { id: 'abcdefgh', status: 'unknown', error: null } };
      if (order === 'after') {
        saves[0].resolve({ ok: false, error: LOST });
        await tab.settle();
        saves[0].reloaded(reload, LOST);
      } else {
        saves[0].reloaded(reload, LOST);
        saves[0].resolve({ ok: false, error: LOST });
        await tab.settle();
      }
      assert.deepEqual(tab.visible(), [{ message: MAY_OR_MAY_NOT, isError: true }]);
    });
  }

  test(`a lost ${kind} save whose reload fails keeps the may-or-may-not toast and says the reload failed`, async () => {
    const tab = await loadedTab();
    makeSave(tab);
    await tab.settle();
    tab.timers[tab.timers.length - 1].callback();
    await tab.settle();
    await expectOutcomeReload(tab);
    await tab.fail({ status: 0, statusText: 'error' });
    assert.deepEqual(tab.visible(), [
      { message: MAY_OR_MAY_NOT, isError: true },
      { message: 'Unable to load configuration.', isError: true },
    ]);
  });
}

test('one lost save\'s outcome does not dismiss another lost save\'s toast', async () => {
  const tab = await loadedTab();
  const saves = heldSaves(tab);
  TOAST_SAVES.logging(tab);
  TOAST_SAVES.add(tab);
  assert.equal(saves.length, 2);
  saves[0].resolve({ ok: false, error: LOST });
  saves[1].resolve({ ok: false, error: LOST });
  await tab.settle();
  assert.equal(tab.messages.length, 2);
  const applied = { message: 'The miner\'s answer was lost, but the change was saved after all.', isError: false };
  saves[0].reloaded({ ok: true, config: {}, request: { id: 'first-id', status: 'applied', error: null } }, LOST);
  assert.equal(tab.messages[0].dismissed, true);
  assert.deepEqual(tab.visible(), [{ message: MAY_OR_MAY_NOT, isError: true }, applied]);
  // The second save's outcome dismisses only its own toast.
  saves[1].reloaded({ ok: true, config: {}, request: { id: 'second-id', status: 'cancelled', error: null } }, LOST);
  assert.equal(tab.messages[1].dismissed, true);
  assert.deepEqual(tab.visible(), [
    applied,
    { message: 'The miner did not receive the change in time, so it was not saved. You can try again.', isError: true },
  ]);
});

test('a lost dialog save whose reload fails shows no load-failure toast', async () => {
  const { tab } = await lostDialogSave();
  await tab.fail({ status: 0, statusText: 'error' });
  assert.match(tab.field('#streamer-settings-error').textContent, /may or may not have been saved/);
  assert.deepEqual(tab.messages, []);
});

test('a refused dialog save whose reload fails still says the reload failed', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'follow_raid', false);
  submitDialog(tab);
  await tab.fail({ status: 400, responseJSON: { error: 'Refused.' } });
  assert.equal(tab.field('#streamer-settings-error').textContent, 'Refused.');
  await tab.fail({ status: 0, statusText: 'error' });
  assert.deepEqual(tab.visible(), [{ message: 'Unable to load configuration.', isError: true }]);
  assert.equal(tab.field('#streamer-settings-error').textContent, 'Refused.');
});

for (const order of ['after', 'before']) {
  test(`a dialog save's failed reload reported ${order} its result is toasted only when the save was refused`, async () => {
    for (const [saveError, toasted] of [[LOST, false], [{ status: 400, responseJSON: { error: 'Refused.' } }, true]]) {
      const tab = await dialogTab();
      tab.click(`${ALICE_ROW} .configure-streamer`);
      setDialogField(tab, 'follow_raid', false);
      const held = heldDialogSave(tab);
      submitDialog(tab);
      const reload = { ok: false, error: { status: 0, statusText: 'error' } };
      if (order === 'after') {
        held.resolve({ ok: false, error: saveError });
        await tab.settle();
        held.reloaded(reload, saveError);
      } else {
        held.reloaded(reload, saveError);
        held.resolve({ ok: false, error: saveError });
        await tab.settle();
      }
      assert.deepEqual(tab.visible(), toasted ? [{ message: 'Unable to load configuration.', isError: true }] : []);
    }
  });
}

test('a dialog save checks the changed values before sending them', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  submitDialog(tab);
  // Nothing changed: nothing is sent and the dialog stays.
  assert.equal(tab.sent.length, 1);
  assert.equal(dialogOpen(tab), true);
  assert.match(tab.field('#streamer-settings-error').textContent, /Nothing has changed/);

  setDialogField(tab, 'bet_percentage', '150');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /from 0 to 100/);
  assert.equal(tab.context.document.activeElement, dialogField(tab, 'bet_percentage'));

  setDialogField(tab, 'bet_percentage', '7');
  setDialogField(tab, 'bet_delay_mode', 'PERCENTAGE');
  assert.equal(tab.field('#streamer-settings-delay-label').textContent, 'Delay (share of the window, 0 to 1)');
  assert.equal(dialogField(tab, 'bet_delay').getAttribute('max'), '1');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /share of the window from 0 to 1/);
  setDialogField(tab, 'bet_delay', '0.2');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { bet: { percentage: 7, delay_mode: 'PERCENTAGE', delay: 0.2 } });
});

test('a custom streak window is kept unless the user changes it', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { favorite: true });
  await tab.answer(aliceReply({ favorite: true }));

  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'streak_only', false);
  assert.equal(dialogField(tab, 'streak_only_minutes').props.disabled, true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[2].payload.settings, { streak_only: false });
  await tab.answer(aliceReply({ favorite: true, streak_only: false }));

  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'streak_only', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[3].payload.settings, { streak_only: true });
});

test('a filter the global streamer settings set can\'t be turned off in the dialog', async () => {
  const filter = { by: 'TOTAL_USERS', where: 'LTE', value: 800 };
  const tab = await dialogTab(aliceReply({}, { filter_condition: filter }, {
    streamer_defaults: { bet: { filter_condition: filter } },
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, true);
  assert.equal(dialogField(tab, 'filter_enabled').props.disabled, true);
  assert.equal(tab.field('#streamer-settings-filter-locked').props.hidden, false);
  assert.equal(dialogField(tab, 'filter_value').props.disabled, false);
  setDialogField(tab, 'filter_value', '500');
  submitDialog(tab);
  await tab.settle();
  // Only the part changed: the server keeps the rest as config.py has it.
  assert.deepEqual(tab.sent[1].payload.settings, { bet: { filter_condition: { value: 500 } } });
});

// The note of a list where name (as the server names it) is listed twice.
function listedTwice(name) {
  return new RegExp(`^${name} is listed more than once in STREAMERS in config\\.py\\. Remove the extra entry in config\\.py before configuring any streamer's settings\\.$`);
}

const LISTED_TWICE = listedTwice('alice');

// A username listed twice, in two cases, as the server compares them.
function aliceTwice() {
  return configReply({
    streamers: [
      { username: 'alice', settings: aliceSettings({ points_limit: 1 }) },
      { username: 'bob', settings: aliceSettings() },
      { username: 'Alice', settings: aliceSettings({ points_limit: 2 }) },
    ],
  });
}

function clickEach(nodes) {
  nodes.forEach((node) => node.handlers.filter((item) => item.events.includes('click'))
    .forEach((item) => item.handler.call(node, {})));
}

// Every Configure button is disabled, each saying which username is
// listed twice, and none opens the dialog.
function assertAllListedTwice(tab, buttons, pattern) {
  assert.ok(buttons.length);
  buttons.forEach((button) => {
    assert.equal(button.props.disabled, true);
    assert.match(button.getAttribute('title'), pattern);
    // Its description is the same text, for screen readers.
    const note = tab.field(`#${button.getAttribute('aria-describedby')}`);
    assert.match(note.textContent, pattern);
    assert.equal(note.getAttribute('hidden'), 'hidden');
  });
  assert.equal(new Set(buttons.map((button) => button.getAttribute('aria-describedby'))).size, buttons.length);
  clickEach(buttons);
  assert.equal(dialogOpen(tab), false);
}

test('while a username is listed twice no streamer can be configured, and the buttons say why', async () => {
  const tab = await dialogTab(aliceTwice());
  const buttons = () => select([tab.root], '.configure-streamer');
  // bob too: the server refuses every save while alice is listed twice.
  assertAllListedTwice(tab, buttons(), LISTED_TWICE);

  // Once config.py lists it once, it can be configured again.
  tab.context.loadWebConfig();
  await tab.answer(aliceReply());
  const [button] = buttons();
  assert.notEqual(button.props.disabled, true);
  assert.equal(button.getAttribute('title'), null);
  assert.equal(button.getAttribute('aria-describedby'), null);
  clickEach([button]);
  assert.equal(dialogOpen(tab), true);
  tab.click('#streamer-settings-cancel');

  // And a redraw that lists it twice again disables it again.
  tab.context.loadWebConfig();
  await tab.answer(aliceTwice());
  assertAllListedTwice(tab, buttons(), LISTED_TWICE);
});

// one listed twice, two once, as the review found them.
function oneTwiceReply() {
  return configReply({
    streamers: ['one', 'one', 'two'].map((username) => ({ username, settings: aliceSettings() })),
  });
}

test('a username listed twice disables the Configure buttons of the others too', async () => {
  const tab = await dialogTab(oneTwiceReply());
  const buttons = () => select([tab.root], '.configure-streamer');
  assert.equal(buttons().length, 3);
  assertAllListedTwice(tab, buttons(), listedTwice('one'));

  // Once config.py lists one once, every streamer can be configured again.
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: ['one', 'two'].map((username) => ({ username, settings: aliceSettings() })),
  }));
  buttons().forEach((button) => {
    assert.notEqual(button.props.disabled, true);
    assert.equal(button.getAttribute('title'), null);
    assert.equal(button.getAttribute('aria-describedby'), null);
  });
  tab.click('.config-streamer[data-username="two"] .configure-streamer');
  assert.equal(dialogOpen(tab), true);
});

test('an open dialog\'s save is refused once another username is listed twice', async () => {
  const tab = await dialogTab(configReply({
    streamers: ['one', 'two'].map((username) => ({ username, settings: aliceSettings() })),
  }));
  tab.click('.config-streamer[data-username="two"] .configure-streamer');
  setDialogField(tab, 'favorite', true);
  await reloadBehindDialog(tab, oneTwiceReply());
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, listedTwice('one'));
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-cancel'));
  assert.equal(dialogField(tab, 'favorite').props.checked, true);

  // Listed once again, two's save goes through.
  await reloadBehindDialog(tab, configReply({
    streamers: ['one', 'two'].map((username) => ({ username, settings: aliceSettings() })),
  }));
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload, { action: 'update_streamer', username: 'two', settings: { favorite: true } });
});

test('usernames named like Object properties are counted like any other', async () => {
  for (const name of ['constructor', '__proto__']) {
    const tab = await dialogTab(configReply({
      streamers: [name, 'bob', name].map((username) => ({ username, settings: aliceSettings() })),
    }));
    assertAllListedTwice(tab, select([tab.root], '.configure-streamer'), listedTwice(name));
  }
  // And listed once, not as a duplicate.
  const tab = await dialogTab(configReply({
    streamers: ['constructor', '__proto__', 'hasOwnProperty'].map((username) => ({ username, settings: aliceSettings() })),
  }));
  select([tab.root], '.configure-streamer').forEach((button) => {
    assert.notEqual(button.props.disabled, true);
  });
  tab.click('.config-streamer[data-username="__proto__"] .configure-streamer');
  assert.equal(dialogOpen(tab), true);
});

// Every setting a streamer has, as a streamer's "unknown" or "locked" lists
// name them.
const EVERY_SETTING = [
  'favorite', 'watch_streak', 'streak_only', 'points_limit', 'claim_drops', 'claim_moments', 'follow_raid',
  'community_goals', 'chat', 'gift_sub_thanks', 'gift_sub_message', 'make_predictions',
  'bet.strategy', 'bet.percentage', 'bet.percentage_gap', 'bet.max_points', 'bet.minimum_points',
  'bet.stealth_mode', 'bet.delay_mode', 'bet.delay', 'bet.filter_condition',
];

function aliceWith(access, extra = {}) {
  return configReply({
    streamers: [{ username: 'alice', settings: aliceSettings(), unknown: [], locked: [], ...access }],
    ...extra,
  });
}

test('settings the dashboard can\'t read open as unknown and are sent once filled in', async () => {
  const tab = await dialogTab(aliceWith({
    unknown: ['favorite', 'points_limit', 'bet.strategy', 'bet.delay_mode', 'bet.filter_condition'],
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);

  assert.equal(dialogField(tab, 'favorite').props.indeterminate, true);
  assert.equal(dialogField(tab, 'favorite').props.checked, false);
  assert.equal(dialogField(tab, 'points_limit').value, '');
  assert.equal(dialogField(tab, 'points_limit').getAttribute('placeholder'), 'Unknown: set in config.py');
  assert.equal(dialogField(tab, 'bet_strategy').value, '');
  assert.equal(dialogField(tab, 'bet_strategy').children[0].textContent, 'Unknown: set in config.py');
  assert.equal(dialogField(tab, 'filter_enabled').props.indeterminate, true);
  assert.equal(dialogField(tab, 'filter_value').props.disabled, true);
  // A known field keeps its value and hint.
  assert.equal(dialogField(tab, 'bet_percentage').value, '5');
  assert.equal(dialogField(tab, 'streak_only_minutes').getAttribute('placeholder'), 'Default (about 10)');

  // Untouched, they aren't sent.
  setDialogField(tab, 'chat', 'NEVER');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { chat: 'NEVER' });
  await tab.answer(aliceWith({
    unknown: ['favorite', 'points_limit', 'bet.strategy', 'bet.delay_mode', 'bet.filter_condition'],
  }));

  // Filled in, they are, even with the value the dashboard stood in with.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', false);
  setDialogField(tab, 'bet_strategy', 'HIGH_ODDS');
  setDialogField(tab, 'bet_delay', '3');
  submitDialog(tab);
  // A delay needs a mode to go with it when config.py's can't be read.
  assert.equal(tab.sent.length, 2);
  assert.match(tab.field('#streamer-settings-error').textContent, /choose one to go with the delay/);
  assert.equal(tab.context.document.activeElement, dialogField(tab, 'bet_delay_mode'));
  setDialogField(tab, 'bet_delay_mode', 'FROM_START');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[2].payload.settings, {
    favorite: false,
    bet: { strategy: 'HIGH_ODDS', delay_mode: 'FROM_START', delay: 3 },
  });
});

test('settings the dashboard can\'t change are disabled, and all of them make the dialog read-only', async () => {
  let tab = await dialogTab(aliceWith({ unknown: ['points_limit'], locked: ['points_limit'] }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, true);
  assert.equal(dialogField(tab, 'favorite').props.disabled, false);
  assert.equal(tab.field('#streamer-settings-locked').props.hidden, false);
  assert.match(tab.field('#streamer-settings-locked').textContent, /shown disabled/);
  assert.equal(tab.field('#streamer-settings-save').props.disabled, false);
  // A save and its failure leave it disabled.
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.fail({ status: 400, responseJSON: { error: 'Refused.' } });
  assert.equal(dialogField(tab, 'points_limit').props.disabled, true);

  tab = await dialogTab(aliceWith({ unknown: EVERY_SETTING, locked: EVERY_SETTING }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.ok(select([tab.root], '#streamer-settings-form [name]').every((node) => node.props.disabled === true));
  assert.equal(tab.field('#streamer-settings-save').props.disabled, true);
  assert.match(tab.field('#streamer-settings-locked').textContent, /Edit them in config\.py/);
  // Read-only, it opens on its Close button, and the keys stay inside.
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-cancel'));
  const modal = tab.field(DIALOG);
  const keydown = modal.handlers.find((item) => item.events.includes('keydown'));
  const press = (shiftKey) => {
    let prevented = false;
    keydown.handler.call(modal, { key: 'Tab', shiftKey, preventDefault() { prevented = true; } });
    return prevented;
  };
  // Close (×) and Close are its only controls.
  assert.equal(press(false), true);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-close'));
  assert.equal(press(true), true);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-cancel'));
  // From the card itself, Shift+Tab goes to the last control, not out.
  tab.context.document.focused = tab.field('#streamer-settings-form');
  assert.equal(press(true), true);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-cancel'));
  tab.click('#streamer-settings-close');
  assert.equal(dialogOpen(tab), false);
});

test('no limit can\'t be chosen while the global streamer settings set a limit', async () => {
  const defaults = (limit) => ({ streamer_defaults: { points_limit: limit, bet: { filter_condition: null } } });
  let tab = await dialogTab(aliceWith({}, defaults(1000)));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'no_points_limit').props.checked, false);
  assert.equal(dialogField(tab, 'no_points_limit').props.disabled, true);
  assert.equal(tab.field('#streamer-settings-points-limit-note').props.hidden, false);
  assert.match(tab.field('#streamer-settings-points-limit-note').textContent, /limit of 1000, so this streamer can have its own limit but not none/);
  // An emptied box is a mistake, not no limit.
  setDialogField(tab, 'points_limit', '');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /points limit must be a whole number/);

  tab = await dialogTab(aliceWith({}, { ...defaults(null), streamer_defaults_unknown: ['points_limit'] }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'no_points_limit').props.disabled, true);
  assert.match(tab.field('#streamer-settings-points-limit-note').textContent, /may set a limit/);

  // With none set globally, No limit is a choice, and it turns the box off.
  tab = await dialogTab(aliceWith({}, defaults(null)));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(tab.field('#streamer-settings-points-limit-note').props.hidden, true);
  assert.equal(dialogField(tab, 'no_points_limit').props.disabled, false);
  setDialogField(tab, 'no_points_limit', true);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { points_limit: null });
});

test('an unknown points limit can be removed with No limit', async () => {
  const tab = await dialogTab(aliceWith({ unknown: ['points_limit'] }, {
    streamer_defaults: { points_limit: null, bet: { filter_condition: null } },
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'no_points_limit').props.indeterminate, true);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, false);
  setDialogField(tab, 'no_points_limit', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { points_limit: null });
});

// The tab reloads while the dialog is open, and redraws the rows from reply.
async function reloadBehindDialog(tab, reply) {
  tab.context.loadWebConfig();
  await tab.answer(reply);
  assert.equal(dialogOpen(tab), true);
}

test('a dialog save checks the streamer\'s access as the tab has it at save time', async () => {
  const tab = await dialogTab(aliceWith({}));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'points_limit', '250');
  setDialogField(tab, 'favorite', true);
  // config.py now writes alice's points limit in a way the dashboard can't change.
  await reloadBehindDialog(tab, aliceWith({ unknown: ['points_limit'], locked: ['points_limit'] }));
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, /now one the dashboard can't change/);
  assert.equal(dialogField(tab, 'points_limit').props.disabled, true);
  assert.equal(tab.field('#streamer-settings-locked').props.hidden, false);
});

test('a dialog save checks the global defaults as the tab has them at save time', async () => {
  const defaults = (limit) => ({ streamer_defaults: { points_limit: limit, bet: { filter_condition: null } } });
  const tab = await dialogTab(aliceWith({}, defaults(null)));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'no_points_limit', true);
  // The global streamer_settings now set a limit, which a None would take.
  await reloadBehindDialog(tab, aliceWith({}, defaults(1000)));
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, /set a points limit of 1000/);
});

test('a global filter set since the dialog opened refuses the save and leaves the filter fields alone', async () => {
  const filter = { by: 'TOTAL_USERS', where: 'LTE', value: 800 };
  const defaults = (condition) => ({ streamer_defaults: { points_limit: null, bet: { filter_condition: condition } } });
  const tab = await dialogTab(aliceWith({}, defaults(null)));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  const filterFields = ['filter_enabled', 'filter_by', 'filter_where', 'filter_value'];
  const shown = () => filterFields.map((name) => {
    const node = dialogField(tab, name);
    return { name, value: node.value, checked: node.props.checked, indeterminate: node.props.indeterminate, disabled: node.props.disabled };
  });
  const before = shown();
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, false);
  // The global streamer_settings now set a filter, which is on for alice too.
  await reloadBehindDialog(tab, aliceWith({}, defaults(filter)));
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, /Close the dialog and open it again/);
  assert.deepEqual(shown(), before);
  // Trying again in the same dialog is refused the same way.
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.deepEqual(shown(), before);

  // Opened again, the dialog shows the global filter, and a save leaves it out.
  tab.click('#streamer-settings-close');
  tab.click('#confirm-modal-confirm');
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, true);
  assert.equal(dialogField(tab, 'filter_enabled').props.disabled, true);
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload.settings, { favorite: true });
});

test('a dialog save reads its changes against the unknown settings it opened with', async () => {
  const tab = await dialogTab(aliceWith({ unknown: ['favorite'] }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'favorite').props.indeterminate, true);
  setDialogField(tab, 'favorite', false);
  // config.py now writes alice's favorite in a way the dashboard can read.
  await reloadBehindDialog(tab, aliceWith({ settings: aliceSettings({ favorite: true }) }));
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload.settings, { favorite: false });
});

test('a dialog save is refused once the streamer is gone from the list', async () => {
  const tab = await dialogTab(aliceWith({}));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  await reloadBehindDialog(tab, configReply({ streamers: [] }));
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, /alice is no longer in the Streamers list/);
});

test('a dialog save is refused once its username is listed twice, as the server would', async () => {
  const tab = await dialogTab(aliceWith({}));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  // config.py now lists alice twice.
  await reloadBehindDialog(tab, aliceTwice());
  const sent = tab.sent.length;
  submitDialog(tab);
  await tab.settle();
  assert.equal(tab.sent.length, sent);
  assert.match(tab.field('#streamer-settings-error').textContent, LISTED_TWICE);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-cancel'));
  assert.equal(dialogField(tab, 'favorite').props.checked, true);

  // Closed, the focus doesn't go to a disabled button.
  tab.click('#streamer-settings-cancel');
  tab.click('#confirm-modal-confirm');
  assert.equal(dialogOpen(tab), false);
  assert.notEqual(tab.context.document.activeElement.disabled, true);

  // Listed once again (in another case), it saves.
  tab.context.loadWebConfig();
  await tab.answer(configReply({ streamers: [{ username: 'ALICE', settings: aliceSettings() }] }));
  tab.click('.config-streamer[data-username="ALICE"] .configure-streamer');
  setDialogField(tab, 'favorite', true);
  await reloadBehindDialog(tab, configReply({ streamers: [{ username: 'alice', settings: aliceSettings() }] }));
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[tab.sent.length - 1].payload, { action: 'update_streamer', username: 'ALICE', settings: { favorite: true } });
});

test('Close and Cancel ask before discarding changes, and only then', async () => {
  const tab = await dialogTab();
  // Nothing changed: it closes without asking.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  tab.click('#streamer-settings-cancel');
  assert.equal(dialogOpen(tab), false);
  assert.equal(confirmOpen(tab), false);
  // Changed and changed back is unchanged.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'chat', 'NEVER');
  setDialogField(tab, 'chat', 'ONLINE');
  tab.click('#streamer-settings-close');
  assert.equal(dialogOpen(tab), false);
  assert.equal(confirmOpen(tab), false);

  // Changed: the in-page dialog asks, over the Configure dialog.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'points_limit', '999');
  setDialogField(tab, 'favorite', true);
  tab.click('#streamer-settings-close');
  assert.equal(confirmOpen(tab), true);
  assert.equal(tab.field(CONFIRM).getAttribute('aria-hidden'), 'false');
  assert.equal(tab.field('#confirm-modal-title').textContent, 'Discard changes?');
  assert.equal(tab.field('#confirm-modal-message').textContent, 'Discard your unsaved changes to alice\'s settings?');
  assert.equal(tab.field('#confirm-modal-confirm').textContent, 'Discard');
  assert.equal(tab.context.document.activeElement, tab.field('#confirm-modal-cancel'));
  assert.equal(dialogOpen(tab), true);

  // Declined, with Cancel, Escape or the backdrop: the dialog stays with
  // what the user entered, and the Close button used gets the focus back.
  const declines = [
    ['#streamer-settings-close', () => tab.click('#confirm-modal-cancel')],
    ['#streamer-settings-cancel', () => pressEscape(tab)],
    ['#streamer-settings-close', () => clickConfirmBackdrop(tab)],
  ];
  declines.forEach(([closer, decline], index) => {
    if (index) tab.click(closer);
    assert.equal(confirmOpen(tab), true);
    decline();
    assert.equal(confirmOpen(tab), false);
    assert.equal(tab.field(CONFIRM).getAttribute('aria-hidden'), 'true');
    assert.equal(dialogOpen(tab), true);
    assert.equal(dialogField(tab, 'points_limit').value, '999');
    assert.equal(dialogField(tab, 'favorite').props.checked, true);
    assert.equal(tab.context.document.activeElement, tab.field(closer));
  });

  // Accepted, it closes, and opens again with config.py's settings.
  tab.click('#streamer-settings-cancel');
  tab.click('#confirm-modal-confirm');
  assert.equal(confirmOpen(tab), false);
  assert.equal(dialogOpen(tab), false);
  assert.equal(tab.context.document.activeElement, tab.field(`${ALICE_ROW} .configure-streamer`));
  assert.equal(tab.sent.length, 1);
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'points_limit').value, '100');
});

test('the discard question takes the clicks and keys over the Configure dialog, and gives them back', async () => {
  const tab = await dialogTab();
  const panel = tab.field('#config-panel');
  const confirm = tab.field(CONFIRM);
  const modal = tab.field(DIALOG);
  tab.click(`${ALICE_ROW} .configure-streamer`);
  // The Configure dialog made the rest of the page inert, the question too.
  assert.equal(confirm.inert, true);
  setDialogField(tab, 'favorite', true);
  tab.click('#streamer-settings-close');
  assert.equal(confirm.inert, false);
  assert.equal(modal.inert, true);
  assert.equal(panel.inert, true);
  // It comes before the Configure dialog in the page: style.css puts it above.
  assert.equal(tab.$(CONFIRM).hasClass('is-stacked'), true);

  // The Configure dialog's Tab handling leaves the question alone.
  tab.context.document.focused = tab.field('#confirm-modal-confirm');
  const keydown = modal.handlers.find((item) => item.events.includes('keydown'));
  let prevented = false;
  keydown.handler.call(modal, { key: 'Tab', shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(tab.context.document.activeElement, tab.field('#confirm-modal-confirm'));

  // A second click on a Close button doesn't ask again or replace it.
  const callback = tab.context.confirmDialogCallback;
  tab.click('#streamer-settings-cancel');
  tab.click('#streamer-settings-close');
  assert.equal(tab.context.confirmDialogCallback, callback);
  assert.equal(modal.inert, true);

  // Declined: each is as the Configure dialog left it.
  tab.click('#confirm-modal-cancel');
  assert.equal(confirm.inert, true);
  assert.equal(modal.inert, false);
  assert.equal(panel.inert, true);
  assert.equal(tab.$(CONFIRM).hasClass('is-stacked'), false);
  assert.equal(tab.$(tab.root).hasClass('streamer-settings-open'), true);

  // Accepted: the Configure dialog closes and the page is back.
  tab.click('#streamer-settings-close');
  tab.click('#confirm-modal-confirm');
  assert.equal(dialogOpen(tab), false);
  assert.notEqual(confirm.inert, true);
  assert.notEqual(modal.inert, true);
  assert.equal(panel.inert, false);
  assert.equal(tab.$(CONFIRM).hasClass('is-stacked'), false);
  assert.equal(tab.$(tab.root).hasClass('streamer-settings-open'), false);
});

// The user presses Tab (or Shift+Tab) on the confirmation dialog; returns
// whether its handler kept the browser from moving the focus itself.
function tabOnConfirm(tab, shiftKey) {
  const confirm = tab.field(CONFIRM);
  const handlers = confirm.handlers.filter((item) => item.events.includes('keydown'));
  assert.equal(handlers.length, 1);
  let prevented = false;
  handlers[0].handler.call(confirm, { key: 'Tab', shiftKey, preventDefault() { prevented = true; } });
  return prevented;
}

test('Tab and Shift+Tab stay on the discard question shown over the Configure dialog', async () => {
  const tab = await dialogTab();
  const cancel = tab.field('#confirm-modal-cancel');
  const discard = tab.field('#confirm-modal-confirm');
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  tab.click('#streamer-settings-close');
  assert.equal(confirmOpen(tab), true);
  assert.equal(tab.context.document.activeElement, cancel);

  // From the last button, Tab goes to the first, and Shift+Tab back.
  tab.context.document.focused = discard;
  assert.equal(tabOnConfirm(tab, false), true);
  assert.equal(tab.context.document.activeElement, cancel);
  assert.equal(tabOnConfirm(tab, true), true);
  assert.equal(tab.context.document.activeElement, discard);
  // Between them the browser moves the focus.
  tab.context.document.focused = cancel;
  assert.equal(tabOnConfirm(tab, false), false);
  assert.equal(tab.context.document.activeElement, cancel);
  tab.context.document.focused = discard;
  assert.equal(tabOnConfirm(tab, true), false);
  // From the dialog itself, Tab goes to the first button, Shift+Tab to the last.
  tab.context.document.focused = tab.field(CONFIRM);
  assert.equal(tabOnConfirm(tab, false), true);
  assert.equal(tab.context.document.activeElement, cancel);
  tab.context.document.focused = tab.field(CONFIRM);
  assert.equal(tabOnConfirm(tab, true), true);
  assert.equal(tab.context.document.activeElement, discard);
  // A disabled button is skipped.
  discard.props.disabled = true;
  tab.context.document.focused = cancel;
  assert.equal(tabOnConfirm(tab, false), true);
  assert.equal(tab.context.document.activeElement, cancel);
  assert.equal(tabOnConfirm(tab, true), true);
  assert.equal(tab.context.document.activeElement, cancel);
  discard.props.disabled = false;

  // The Configure dialog's own handler leaves the keys to the question.
  const modal = tab.field(DIALOG);
  const keydown = modal.handlers.find((item) => item.events.includes('keydown'));
  let prevented = false;
  tab.context.document.focused = discard;
  keydown.handler.call(modal, { key: 'Tab', shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(tab.context.document.activeElement, discard);

  // Once the question is answered, the handler does nothing.
  tab.click('#confirm-modal-cancel');
  assert.equal(confirmOpen(tab), false);
  tab.context.document.focused = discard;
  assert.equal(tabOnConfirm(tab, false), false);
  assert.equal(tab.context.document.activeElement, discard);
});

test('Tab and Shift+Tab stay on a confirmation shown on its own', async () => {
  const tab = await dialogTab();
  const cancel = tab.field('#confirm-modal-cancel');
  const remove = tab.field('#confirm-modal-confirm');
  tab.click(`${ALICE_ROW} .remove-streamer`);
  assert.equal(confirmOpen(tab), true);
  assert.equal(tab.field('#confirm-modal-title').textContent, 'Remove streamer?');
  assert.equal(dialogOpen(tab), false);
  assert.equal(tab.context.document.activeElement, cancel);
  assert.equal(tabOnConfirm(tab, true), true);
  assert.equal(tab.context.document.activeElement, remove);
  assert.equal(tabOnConfirm(tab, false), true);
  assert.equal(tab.context.document.activeElement, cancel);
  // Other keys are left alone.
  const confirm = tab.field(CONFIRM);
  let prevented = false;
  confirm.handlers.find((item) => item.events.includes('keydown'))
    .handler.call(confirm, { key: 'Enter', shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  tab.click('#confirm-modal-cancel');
  assert.equal(confirmOpen(tab), false);
});

test('a discard question outlived by its dialog closes nothing else', async () => {
  const tab = await dialogTab();
  const confirm = tab.field(CONFIRM);
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  tab.click('#streamer-settings-close');
  const onConfirm = tab.context.confirmDialogCallback;
  const onCancel = tab.context.confirmDialogCancel;
  // The dialog closes some other way: the question goes with it, and the
  // page is as it was before either opened.
  tab.context.closeStreamerSettings();
  assert.equal(dialogOpen(tab), false);
  assert.equal(confirmOpen(tab), false);
  assert.notEqual(confirm.inert, true);
  assert.notEqual(tab.field(DIALOG).inert, true);
  assert.equal(tab.field('#config-panel').inert, false);
  assert.equal(tab.$(CONFIRM).hasClass('is-stacked'), false);

  // A late answer to it leaves a dialog opened since alone.
  tab.click(`${ALICE_ROW} .configure-streamer`);
  const focused = tab.context.document.activeElement;
  onConfirm();
  onCancel();
  assert.equal(dialogOpen(tab), true);
  assert.equal(tab.context.document.activeElement, focused);
});

test('the confirmation dialog works as before with no Configure dialog open', async () => {
  const tab = await dialogTab();
  const confirm = tab.field(CONFIRM);
  const panel = tab.field('#config-panel');
  let confirmed = 0;
  const ask = () => tab.context.showConfirmDialog({
    title: 'Remove streamer?', message: 'Remove alice?', onConfirm: () => { confirmed += 1; },
  });
  ask();
  assert.equal(confirmOpen(tab), true);
  assert.equal(tab.field('#confirm-modal-confirm').textContent, 'Remove');
  assert.equal(tab.context.document.activeElement, tab.field('#confirm-modal-cancel'));
  assert.equal(tab.$(CONFIRM).hasClass('is-stacked'), false);
  assert.equal(confirm.inert, undefined);
  assert.equal(panel.inert, undefined);

  tab.click('#confirm-modal-cancel');
  assert.equal(confirmOpen(tab), false);
  ask();
  pressEscape(tab);
  assert.equal(confirmOpen(tab), false);
  ask();
  // A click inside the card isn't one on the backdrop.
  confirm.handlers.filter((item) => item.events.includes('click'))
    .forEach((item) => item.handler.call(confirm, { target: tab.field('#confirm-modal-title') }));
  assert.equal(confirmOpen(tab), true);
  clickConfirmBackdrop(tab);
  assert.equal(confirmOpen(tab), false);
  assert.equal(confirmed, 0);

  ask();
  tab.click('#confirm-modal-confirm');
  assert.equal(confirmOpen(tab), false);
  assert.equal(confirmed, 1);
  assert.equal(confirm.inert, undefined);
  assert.equal(panel.inert, undefined);
  // Escape with nothing shown does nothing.
  pressEscape(tab);
  assert.equal(confirmed, 1);
});

test('a dialog closed by its save doesn\'t ask', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.answer(aliceReply({ favorite: true }));
  assert.equal(dialogOpen(tab), false);
  assert.equal(confirmOpen(tab), false);
});

test('a refused dialog save shows its reason in the dialog only', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.fail({ status: 400, responseJSON: { error: 'alice is listed more than once in STREAMERS in config.py.' } });
  assert.match(tab.field('#streamer-settings-error').textContent, /listed more than once/);
  assert.deepEqual(tab.messages.filter((item) => item.isError), []);

  // No answer: the dialog says so, and no toast repeats it.
  await tab.answer(aliceReply());
  submitDialog(tab);
  await tab.settle();
  tab.timers[tab.timers.length - 1].callback();
  await tab.settle();
  await expectOutcomeReload(tab);
  await tab.answer(aliceReply());
  assert.match(tab.field('#streamer-settings-error').textContent, /may or may not have been saved/);
  assert.deepEqual(tab.messages.filter((item) => item.isError), []);

  // The other sections still report their failures.
  tab.click('#streamer-settings-cancel');
  tab.click('#confirm-modal-confirm');
  assert.equal(dialogOpen(tab), false);
  tab.submit('category-settings-form', 'saveCategorySettings');
  await tab.fail({ status: 400, responseJSON: { error: 'Refused.' } });
  assert.deepEqual(tab.messages.filter((item) => item.isError), [{ message: 'Refused.', isError: true }]);
});

// Alice's reply with the bet fields inherited names taken from the global
// streamer_settings, which set bet.
function aliceInheriting(inherited, bet = {}, extra = {}) {
  return aliceWith({ inherited, ...extra.access }, {
    streamer_defaults: {
      points_limit: null,
      bet: {
        strategy: 'SMART', percentage: 5, percentage_gap: 20, max_points: 50000, minimum_points: 0,
        stealth_mode: false, delay_mode: 'FROM_END', delay: 6, filter_condition: null, ...bet,
      },
    },
    ...extra.reply,
  });
}

test('inherited bet fields open on Global default, and a field set for the streamer can be handed back', async () => {
  const tab = await dialogTab(aliceInheriting(['bet.percentage', 'bet.stealth_mode', 'bet.delay']));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  // Set for alice: her own value, with the global one as the hint and choice.
  assert.equal(dialogField(tab, 'bet_strategy').value, 'HIGH_ODDS');
  assert.equal(dialogField(tab, 'bet_strategy').children[0].textContent, 'Global default (SMART)');
  assert.equal(dialogField(tab, 'bet_strategy').children[0].getAttribute('value'), 'inherit');
  assert.equal(dialogField(tab, 'bet_max_points').value, '50000');
  assert.equal(dialogField(tab, 'bet_max_points').getAttribute('placeholder'), 'Global default: 50000');
  // Inherited: an empty box with the global value, or Global default.
  assert.equal(dialogField(tab, 'bet_percentage').value, '');
  assert.equal(dialogField(tab, 'bet_percentage').getAttribute('placeholder'), 'Global default: 5');
  assert.equal(dialogField(tab, 'bet_stealth_mode').value, 'inherit');
  assert.equal(dialogField(tab, 'bet_stealth_mode').children[0].textContent, 'Global default (Off)');
  assert.equal(dialogField(tab, 'bet_delay').value, '');
  assert.equal(dialogField(tab, 'bet_delay').getAttribute('placeholder'), 'Global default: 6');

  setDialogField(tab, 'bet_strategy', 'inherit');
  setDialogField(tab, 'bet_max_points', '');
  setDialogField(tab, 'bet_percentage', '9');
  setDialogField(tab, 'bet_stealth_mode', 'true');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, {
    bet: { strategy: null, percentage: 9, max_points: null, stealth_mode: true },
  });

  // Opened again, the dialog draws its choices afresh.
  await tab.answer(aliceInheriting(['bet.strategy', 'bet.max_points', 'bet.delay'], {}, {
    reply: {},
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'bet_strategy').value, 'inherit');
  assert.equal(dialogField(tab, 'bet_strategy').children.filter((node) => node.getAttribute('value') === 'inherit').length, 1);
  assert.equal(dialogField(tab, 'bet_max_points').value, '');
});

test('an inherited bet field whose global value is unknown still shows as inherited', async () => {
  const tab = await dialogTab(aliceInheriting(['bet.strategy', 'bet.percentage', 'bet.delay_mode'], {}, {
    access: { unknown: ['bet.strategy', 'bet.percentage', 'bet.delay_mode'] },
    reply: { streamer_defaults_unknown: ['bet.strategy', 'bet.percentage', 'bet.delay_mode'] },
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  const strategy = dialogField(tab, 'bet_strategy');
  assert.equal(strategy.value, 'inherit');
  // No Unknown choice: what alice has is the global default.
  assert.equal(strategy.children[0].textContent, 'Global default (unknown: set in config.py)');
  assert.ok(strategy.children.every((node) => node.getAttribute('value') !== ''));
  assert.equal(dialogField(tab, 'bet_percentage').getAttribute('placeholder'), 'Global default: unknown, set in config.py');
  // The delay box can't say whether the mode makes it a share.
  assert.equal(tab.field('#streamer-settings-delay-label').textContent, 'Delay (seconds)');

  // Untouched, nothing is sent for them.
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { favorite: true });
});

test('the delay box follows the global delay mode while the mode is on Global default', async () => {
  const tab = await dialogTab(aliceInheriting(['bet.delay_mode', 'bet.delay'], { delay_mode: 'PERCENTAGE', delay: 0.5 }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(tab.field('#streamer-settings-delay-label').textContent, 'Delay (share of the window, 0 to 1)');
  setDialogField(tab, 'bet_delay', '4');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /global delay mode in config\.py is PERCENTAGE/);
  setDialogField(tab, 'bet_delay_mode', 'FROM_START');
  assert.equal(tab.field('#streamer-settings-delay-label').textContent, 'Delay (seconds)');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { bet: { delay_mode: 'FROM_START', delay: 4 } });
});

test('an unknown value set for the streamer keeps its Unknown choice beside Global default', async () => {
  const tab = await dialogTab(aliceWith({ unknown: ['bet.strategy'] }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  const strategy = dialogField(tab, 'bet_strategy');
  assert.equal(strategy.value, '');
  assert.equal(strategy.children[0].textContent, 'Unknown: set in config.py');
  assert.equal(strategy.children[1].getAttribute('value'), 'inherit');
  setDialogField(tab, 'bet_strategy', 'inherit');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { bet: { strategy: null } });
});

test('unfinished number text is refused rather than read as an empty box', async () => {
  const tab = await dialogTab(aliceWith({}, { streamer_defaults: { points_limit: null, bet: { filter_condition: null } } }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'points_limit', '-');
  // What the browser reads from the box.
  assert.equal(dialogField(tab, 'points_limit').value, '');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /points limit must be a whole number/);

  setDialogField(tab, 'points_limit', '100');
  setDialogField(tab, 'streak_only_minutes', '1e');
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /streak window must be a whole number/);
  setDialogField(tab, 'streak_only_minutes', '');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { streak_only: true });
});

test('the page behind the open dialog is inert, and the dialog keeps the focus while it saves', async () => {
  const tab = await dialogTab(configReply({
    streamers: [
      { username: 'alice', settings: aliceSettings() },
      { username: 'bob', settings: aliceSettings({ points_limit: 7 }) },
    ],
  }));
  const panel = tab.field('#config-panel');
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(panel.inert, true);
  assert.notEqual(tab.field(DIALOG).inert, true);
  // The toasts stay readable; style.css hides their buttons meanwhile.
  assert.notEqual(tab.field('#toast-container').inert, true);
  assert.equal(tab.$(tab.root).hasClass('streamer-settings-open'), true);
  // Another streamer's dialog doesn't replace an open one.
  tab.click('.config-streamer[data-username="bob"] .configure-streamer');
  assert.equal(tab.field('#streamer-settings-username').textContent, 'alice');
  assert.equal(dialogField(tab, 'points_limit').value, '100');

  setDialogField(tab, 'favorite', true);
  tab.context.document.focused = tab.field('#streamer-settings-save');
  submitDialog(tab);
  // Every control is disabled while the save is out; the card has the focus.
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-form'));
  const keydown = tab.field(DIALOG).handlers.find((item) => item.events.includes('keydown'));
  let prevented = false;
  keydown.handler.call(tab.field(DIALOG), { key: 'Tab', shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-form'));

  await tab.fail({ status: 400, responseJSON: { error: 'Refused.' } });
  assert.equal(tab.context.document.activeElement, tab.field('#streamer-settings-save'));
  assert.equal(panel.inert, true);
  tab.click('#streamer-settings-close');
  tab.click('#confirm-modal-confirm');
  assert.equal(panel.inert, false);
  assert.equal(tab.$(tab.root).hasClass('streamer-settings-open'), false);
});

test('a global filter the dashboard can\'t read leaves the filter unknown, and it can\'t be turned off', async () => {
  const tab = await dialogTab(aliceWith({ unknown: ['bet.filter_condition'] }, {
    streamer_defaults: { points_limit: null, bet: { filter_condition: null } },
    streamer_defaults_unknown: ['bet.filter_condition'],
  }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'filter_enabled').props.indeterminate, true);
  assert.equal(dialogField(tab, 'filter_enabled').props.checked, false);
  assert.equal(dialogField(tab, 'filter_enabled').props.disabled, false);
  assert.equal(tab.field('#streamer-settings-filter-unknown').props.hidden, false);
  assert.equal(tab.field('#streamer-settings-filter-locked').props.hidden, true);

  setDialogField(tab, 'filter_enabled', true);
  setDialogField(tab, 'filter_enabled', false);
  submitDialog(tab);
  assert.equal(tab.sent.length, 1);
  assert.match(tab.field('#streamer-settings-error').textContent, /can't be turned off/);

  setDialogField(tab, 'filter_enabled', true);
  setDialogField(tab, 'filter_by', 'ODDS');
  setDialogField(tab, 'filter_where', 'LT');
  setDialogField(tab, 'filter_value', '3');
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { bet: { filter_condition: { by: 'ODDS', where: 'LT', value: 3 } } });
});

test('a value a box can\'t show is left alone unless the user edits it', async () => {
  // The server reports a message with a line break as unknown.
  let tab = await dialogTab(aliceWith({ settings: aliceSettings({ gift_sub_message: 'Thanks\n{gifter}!' }), unknown: ['gift_sub_message'] }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogField(tab, 'gift_sub_message').value, '');
  assert.equal(dialogField(tab, 'gift_sub_message').getAttribute('placeholder'), 'Unknown: set in config.py');
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { favorite: true });

  // Without that, the box's own value is where the dialog starts from.
  tab = await dialogTab(aliceReply({ gift_sub_message: 'Thanks\n{gifter}!' }));
  tab.click(`${ALICE_ROW} .configure-streamer`);
  setDialogField(tab, 'favorite', true);
  submitDialog(tab);
  await tab.settle();
  assert.deepEqual(tab.sent[1].payload.settings, { favorite: true });
});

test('Configure waits while a restart is pending', async () => {
  const tab = await dialogTab();
  tab.context.showConfirmDialog = (options) => options.onConfirm();
  tab.context.restartMiner();
  assert.equal(tab.field('#restart-miner').props.disabled, true);
  tab.click(`${ALICE_ROW} .configure-streamer`);
  assert.equal(dialogOpen(tab), false);
  assert.match(tab.messages[tab.messages.length - 1].message, /restarting/);
});

test('Tab and Shift+Tab move through the dialog\'s enabled controls and wrap around', async () => {
  const tab = await dialogTab();
  tab.click(`${ALICE_ROW} .configure-streamer`);
  const modal = tab.field(DIALOG);
  const keydown = modal.handlers.find((item) => item.events.includes('keydown'));
  const press = (shiftKey) => {
    let prevented = false;
    keydown.handler.call(modal, { key: 'Tab', shiftKey, preventDefault() { prevented = true; } });
    return prevented;
  };
  const focusable = select([modal], 'input, select, button').filter((node) => !node.disabled);
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  assert.equal(last, tab.field('#streamer-settings-save'));
  // Disabled controls are skipped: the filter's value is off.
  assert.ok(!focusable.includes(dialogField(tab, 'filter_value')));

  // Inside the dialog, Tab is the browser's.
  tab.context.document.focused = focusable[1];
  assert.equal(press(false), false);
  assert.equal(press(true), false);
  assert.equal(tab.context.document.activeElement, focusable[1]);
  // From the last control Tab wraps to the first, and back with Shift+Tab.
  tab.context.document.focused = last;
  assert.equal(press(false), true);
  assert.equal(tab.context.document.activeElement, first);
  assert.equal(press(true), true);
  assert.equal(tab.context.document.activeElement, last);
  // Another key does nothing.
  let prevented = false;
  keydown.handler.call(modal, { key: 'a', preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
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

test('the Wildcard quests checkbox shows config.py\'s setting', async () => {
  const tab = await loadedTab();
  assert.equal(tab.field('#wildcard-quests').props.checked, false);
  assert.equal(tab.field('#wildcard-quests').props.disabled, false);

  tab.context.loadWebConfig();
  await tab.answer(configReply({ wildcard_quests: true }));
  assert.equal(tab.field('#wildcard-quests').props.checked, true);
});

test('Save sources sends the Wildcard quests checkbox', async () => {
  const tab = await loadedTab();
  tab.change('#wildcard-quests', true);

  tab.submit('source-settings-form', 'saveSourceSettings');
  await tab.settle();
  const payload = tab.sent[tab.sent.length - 1].payload;
  assert.equal(payload.action, 'update_sources');
  assert.equal(payload.wildcard_quests, true);
  assert.equal(payload.category_drops_override_streamers, false);
  await tab.answer(configReply({ wildcard_quests: true }));
  assert.equal(tab.context.configEdits.isEdited('wildcard-quests'), false);
  assert.equal(tab.field('#wildcard-quests').props.checked, true);
});

test('a Wildcard quests edit survives another section\'s save', async () => {
  const tab = await loadedTab();
  tab.change('#wildcard-quests', true);

  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  assert.equal(tab.field('#wildcard-quests').props.checked, true);
  assert.equal(tab.context.configEdits.isEdited('wildcard-quests'), true);
});

test('a Wildcard quests checkbox shown read-only is config.py\'s and disabled', async () => {
  const tab = await loadedTab();
  tab.change('#wildcard-quests', true);
  tab.context.loadWebConfig();
  await tab.answer(configReply({ sources_editable: false, wildcard_quests: false }));
  assert.equal(tab.field('#wildcard-quests').props.checked, false);
  assert.equal(tab.field('#wildcard-quests').props.disabled, true);
  assert.equal(tab.context.configEdits.isEdited('wildcard-quests'), false);
});

test('a Wildcard quests checkbox config.py sets out of reach is read-only alone and left out of the save', async () => {
  const tab = await loadedTab();
  tab.change('#wildcard-quests', true);
  tab.context.loadWebConfig();
  await tab.answer(configReply({ wildcard_quests_editable: false, wildcard_quests: false }));
  assert.equal(tab.field('#wildcard-quests').props.checked, false);
  assert.equal(tab.field('#wildcard-quests').props.disabled, true);
  assert.equal(tab.context.configEdits.isEdited('wildcard-quests'), false);
  // The other switches still save.
  assert.equal(tab.field('#category-drops-override-streamers').props.disabled, false);
  tab.change('#category-drops-override-streamers', true);

  tab.submit('source-settings-form', 'saveSourceSettings');
  await tab.settle();
  const payload = tab.sent[tab.sent.length - 1].payload;
  assert.equal(payload.action, 'update_sources');
  assert.equal(payload.category_drops_override_streamers, true);
  assert.equal('wildcard_quests' in payload, false);
});

test('Save sources sends an unchecked Wildcard quests checkbox when it is editable', async () => {
  const tab = await loadedTab();
  tab.context.loadWebConfig();
  await tab.answer(configReply({ wildcard_quests_editable: true, wildcard_quests: true }));
  assert.equal(tab.field('#wildcard-quests').props.disabled, false);
  tab.change('#wildcard-quests', false);

  tab.submit('source-settings-form', 'saveSourceSettings');
  await tab.settle();
  const payload = tab.sent[tab.sent.length - 1].payload;
  assert.equal(payload.wildcard_quests, false);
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
  // config.py is read again before the reorder is sent.
  await expectOutcomeReload(tab);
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
  const typed = tab.field(CHAT_ID);
  typed.focus();
  tab.change(CHAT_ID, '250');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());
  assert.equal(tab.field(CHAT_ID), typed);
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

test('cancelling a restart keeps a notification draft after another section was saved', async () => {
  const tab = await loadedTab();
  tab.change(TOKEN, 'typed-secret');
  tab.change('#console-log-level', 'ERROR');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply());

  tab.context.restartMiner();
  const message = tab.field('#confirm-modal-message').textContent;
  assert.match(message, /unsaved changes/i);
  assert.doesNotMatch(message, /typed-secret/);
  assert.equal(tab.context.document.activeElement, tab.field('#confirm-modal-cancel'));
  tab.click('#confirm-modal-cancel');
  await tab.settle();
  assert.equal(tab.field(TOKEN).value, 'typed-secret');
  assert.equal(tab.sent.length, 2);
});

test('the restart warning clears once the last edit is saved', async () => {
  const tab = await loadedTab();
  tab.change('#console-log-level', 'ERROR');
  tab.submit('logging-settings-form', 'saveLoggingSettings');
  await tab.answer(configReply({ logging: ERROR_LOGGING }));
  tab.context.restartMiner();
  assert.doesNotMatch(tab.field('#confirm-modal-message').textContent, /unsaved changes/i);
  tab.click('#confirm-modal-confirm');
  await tab.settle();
  assert.equal(tab.sent[2].url, '/config/restart');
});

test('restart warns about names typed but not added yet', async () => {
  const tab = await loadedTab();
  for (const field of ['#new-streamer', '#new-category']) {
    tab.change(field, 'example');
    tab.context.restartMiner();
    assert.match(tab.field('#confirm-modal-message').textContent, /unsaved changes/i);
    tab.click('#confirm-modal-cancel');
    tab.change(field, '');
  }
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
  tab.change(TOKEN, 'typed-secret');
  tab.change('#console-log-level', 'ERROR');
  // An edit of a field no longer on the tab, which keep() drops.
  tab.context.configEdits.mark('gone-field');
  const aliceRow = tab.field(ALICE_ROW);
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

  // The streamer rows keep what they showed.
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['alice']);
  assert.equal(tab.field(ALICE_ROW), aliceRow);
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
  const aliceRow = tab.field(ALICE_ROW);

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

  // The rows can't be removed or dragged; their Configure buttons stay
  // enabled, like a row's save (config.py refuses a gone streamer's save).
  assert.equal(tab.sortables['configured-streamers'].disabled, true);
  ['alice', 'carol'].forEach((username) => {
    const remove = streamerRow(tab, username).descendants().find((node) => node.matches('.remove-streamer'));
    assert.equal(remove.disabled, true, username);
    const configure = streamerRow(tab, username).descendants().find((node) => node.matches('.configure-streamer'));
    assert.equal(configure.disabled, false, username);
  });
  assert.equal(clickRemoveStreamer(tab, 'carol').length, 0);
  assert.deepEqual(await dragRows(tab, 'configured-streamers', ['carol', 'alice'], STREAMER_ROW), []);
  assert.equal(tab.field(ALICE_ROW), aliceRow);

  // The next redraw clears the mark.
  tab.context.loadWebConfig();
  await tab.answer(configReply({
    streamers: [{ username: 'alice', settings: { points_limit: 100 } }, { username: 'dave', settings: {} }],
  }));
  assert.deepEqual(tab.rowNames('configured-streamers', STREAMER_ROW), ['alice', 'dave']);
  assert.deepEqual(staleLists(tab), []);
  assert.equal(tab.sortables['configured-streamers'].disabled, false);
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
