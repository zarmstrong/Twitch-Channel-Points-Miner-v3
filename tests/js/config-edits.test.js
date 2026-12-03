'use strict';

// The Config tab's unsaved edits (assets/config_edits.js).
// Run with: node tests/js/config-edits.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const {
  createConfigEdits,
  mergeEditedOrder,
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
  const keys = ['a'];
  const point = edits.savePoint(keys);
  keys.push('b');
  edits.mark('a');
  edits.mark('b');
  // Both marked after the save was sent: still edited.
  edits.saved(point);
  assert.deepEqual(edits.keys().sort(), ['a', 'b']);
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
