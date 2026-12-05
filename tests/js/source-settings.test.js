'use strict';

// The Config tab's Stream sources switches (assets/source_settings.js).
// Run with: node tests/js/source-settings.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const {
  sourceSaveValues,
  sourceSwitchState,
} = require(path.join(__dirname, '..', '..', 'assets', 'source_settings.js'));

const config = (fields) => ({
  sources: {
    streamers: true,
    followers: true,
    categories: true,
    badges: false,
    wildcard_categories: false,
  },
  locked_sources: [],
  sources_editable: true,
  ...fields,
});

const saved = (cfg, checked = {}) => sourceSaveValues(
  Object.keys(cfg.sources).map((source) => {
    const state = sourceSwitchState(source, cfg);
    return {
      source,
      checked: source in checked ? checked[source] : state.checked,
      disabled: state.disabled,
    };
  }),
);

test('streamers and categories have working switches of their own', () => {
  // #443: each source is turned on and off with its own MINE_CONFIG setting.
  const cfg = config();
  for (const source of ['streamers', 'categories']) {
    const state = sourceSwitchState(source, cfg);
    assert.equal(state.checked, true);
    assert.equal(state.disabled, false);
    assert.equal(state.title, '');
  }
  assert.deepEqual(saved(cfg, { streamers: false, categories: false }), {
    streamers: false,
    followers: true,
    categories: false,
    badges: false,
    wildcard_categories: false,
  });
});

test('a source that is off shows off', () => {
  const cfg = config({
    sources: { ...config().sources, streamers: false, categories: false },
  });
  assert.equal(sourceSwitchState('streamers', cfg).checked, false);
  assert.equal(sourceSwitchState('categories', cfg).checked, false);
  assert.equal(saved(cfg).streamers, false);
});

test('a locked source shows off and a save leaves its setting alone', () => {
  // auto_mine_badge_drops can be True while the catalog is off.
  const cfg = config({
    sources: { ...config().sources, badges: false },
    locked_sources: ['badges'],
  });
  const state = sourceSwitchState('badges', cfg);
  assert.equal(state.checked, false);
  assert.equal(state.disabled, true);
  assert.match(state.title, /drop_badge_catalog/);
  assert.equal('badges' in saved(cfg), false);
});

test('a locked wildcard source names its prerequisite', () => {
  const cfg = config({ locked_sources: ['wildcard_categories'] });
  const state = sourceSwitchState('wildcard_categories', cfg);
  assert.equal(state.disabled, true);
  assert.match(state.title, /category_drops_enabled/);
  assert.equal('wildcard_categories' in saved(cfg), false);
});

test('followers without watch streaks say how to change it', () => {
  const cfg = config({ followers_without_watch_streaks: true });
  const state = sourceSwitchState('followers', cfg);
  assert.equal(state.checked, true);
  assert.equal(state.disabled, false);
  assert.match(state.title, /watch streaks/);
  assert.match(state.title, /followers_watch_streak/);
  assert.equal(sourceSwitchState('followers', config()).title, '');
});

test('read-only switches send nothing', () => {
  const cfg = config({ sources_editable: false });
  for (const source of Object.keys(cfg.sources)) {
    assert.equal(sourceSwitchState(source, cfg).disabled, true);
  }
  assert.deepEqual(saved(cfg, { followers: false }), {});
});

test('editable switches show and send what the user ticks', () => {
  const cfg = config();
  assert.equal(sourceSwitchState('followers', cfg).checked, true);
  assert.equal(sourceSwitchState('badges', cfg).disabled, false);
  assert.deepEqual(saved(cfg, { followers: false, badges: true }), {
    streamers: true,
    followers: false,
    categories: true,
    badges: true,
    wildcard_categories: false,
  });
});

test('a missing or odd config shows switches off but editable', () => {
  const state = sourceSwitchState('followers', undefined);
  assert.deepEqual(state, { checked: false, disabled: false, title: '' });
});
