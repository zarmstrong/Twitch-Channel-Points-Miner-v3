'use strict';

// The History tab's streamer lists (assets/history.js): the all-time list
// (GET /history/streamers/all) and the Recent events list both open a
// streamer's drill-down, where Delete history is, so a streamer outside the
// longest window or with only events can be deleted from the tab (#397).
// Run with: node tests/js/history-streamers.test.js

const assert = require('node:assert/strict');
const test = require('node:test');
const path = require('node:path');
const {
  allStreamersHtml,
  eventsHtml,
  streamersScopeLine,
} = require(path.join(__dirname, '..', '..', 'assets', 'history.js'));

const format = (timestamp) => (timestamp ? 'at ' + timestamp : '—');

// The streamers whose drill-down the markup's links open, in order.
function linkedStreamers(html) {
  return [...html.matchAll(/data-history-streamer="([^"]*)"/g)].map((match) => match[1]);
}

test('the all-time list links every streamer to its drill-down', () => {
  const html = allStreamersHtml(
    {
      streamers: [
        { streamer: 'alice', last_seen: 300 },
        { streamer: 'bob', last_seen: 100 },
        { streamer: 'erin', last_seen: null },
      ],
    },
    format,
  );

  assert.deepEqual(linkedStreamers(html), ['alice', 'bob', 'erin']);
  assert.match(html, /at 300/);
  assert.match(html, /at 100/);
  assert.match(html, /—/);
});

test('the all-time list says when no streamer has History', () => {
  for (const payload of [{ streamers: [] }, {}, null]) {
    const html = allStreamersHtml(payload, format);
    assert.deepEqual(linkedStreamers(html), []);
    assert.match(html, /No streamer has History/);
  }
});

test('streamer names are escaped in the lists', () => {
  const name = '<img src=x onerror="alert(1)">&\'';
  const lists = [
    allStreamersHtml({ streamers: [{ streamer: name, last_seen: 1 }] }, format),
    eventsHtml([{ streamer: name, type: '<b>', label: '<i>', ts: 1 }], format),
  ];
  for (const html of lists) {
    assert.doesNotMatch(html, /<img/);
    assert.doesNotMatch(html, /<b>|<i>/);
    assert.match(html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;&amp;&#039;/);
  }
});

test('event streamer names open their drill-down', () => {
  const html = eventsHtml(
    [
      { streamer: 'carol', type: 'win', label: 'A prediction', ts: 10 },
      { streamer: '', type: 'win', label: 'No channel', ts: 5 },
    ],
    format,
  );

  assert.deepEqual(linkedStreamers(html), ['carol']);
  assert.match(html, /A prediction/);
  assert.match(html, /at 10/);
  assert.match(eventsHtml([], format), /No events recorded in this window/);
});

test('the scope line switches between the window and every streamer', () => {
  assert.match(streamersScopeLine('window'), /data-history-streamers-scope="all"/);
  assert.doesNotMatch(streamersScopeLine('window'), /data-history-streamers-scope="window"/);
  assert.match(streamersScopeLine('all'), /data-history-streamers-scope="window"/);
  assert.doesNotMatch(streamersScopeLine('all'), /data-history-streamers-scope="all"/);
});
