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
  always_on_sources: ['streamers', 'categories'],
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

test('always-on sources show on and are left out of a save', () => {
  const cfg = config();
  for (const source of ['streamers', 'categories']) {
    const state = sourceSwitchState(source, cfg);
    assert.equal(state.checked, true);
    assert.equal(state.disabled, true);
    assert.match(state.title, /Always on/);
  }
  assert.deepEqual(saved(cfg), {
    followers: true,
    badges: false,
    wildcard_categories: false,
  });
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

test('followers left out of the list say what that does', () => {
  const cfg = config({ followers_without_watch_streaks: true });
  const state = sourceSwitchState('followers', cfg);
  assert.equal(state.checked, true);
  assert.equal(state.disabled, false);
  assert.match(state.title, /watch streaks/);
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
    followers: false,
    badges: true,
    wildcard_categories: false,
  });
});

test('a missing or odd config shows switches off but editable', () => {
  const state = sourceSwitchState('followers', undefined);
  assert.deepEqual(state, { checked: false, disabled: false, title: '' });
});
