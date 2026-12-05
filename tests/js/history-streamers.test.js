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
  ALL_STREAMERS_MAX_AGE_MS,
  allStreamersBoxHtml,
  allStreamersFetchNeeded,
  allStreamersHtml,
  eventsHtml,
  markHistoryStale,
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

const everyone = {
  streamers: [
    { streamer: 'alice', last_seen: 300 },
    { streamer: 'Bob', last_seen: 100 },
  ],
};

test('the all-time list honours the Streamer filter, ignoring case', () => {
  assert.deepEqual(linkedStreamers(allStreamersHtml(everyone, format, 'bob')), ['Bob']);
  assert.deepEqual(linkedStreamers(allStreamersHtml(everyone, format, '')), ['alice', 'Bob']);

  const html = allStreamersHtml(everyone, format, '<carol>');
  assert.deepEqual(linkedStreamers(html), []);
  assert.match(html, /Streamer filter is set to &lt;carol&gt;, who has no History/);
  assert.doesNotMatch(html, /<carol>/);
});

test('the all-time list matches the Streamer filter as the server cleans names', () => {
  // The filter keeps names as an earlier build stored them; the list has
  // them cleaned (clean_streamer: stripped and lowercased).
  assert.deepEqual(linkedStreamers(allStreamersHtml(everyone, format, ' alice ')), ['alice']);
  assert.deepEqual(linkedStreamers(allStreamersHtml(everyone, format, '\tALICE\n')), ['alice']);
  const html = allStreamersHtml(everyone, format, 'al ice');
  assert.deepEqual(linkedStreamers(html), []);
  assert.match(html, /who has no History/);
});

test('the box shows the list, or why it could not be read, under the scope line', () => {
  const line = streamersScopeLine('all');

  const listed = allStreamersBoxHtml({ payload: everyone }, format, 'alice');
  assert.ok(listed.startsWith(line));
  assert.deepEqual(linkedStreamers(listed), ['alice']);

  // A failed read leaves the way back to the window's list.
  const failed = allStreamersBoxHtml({ error: 'HTTP 500' }, format, '');
  assert.ok(failed.startsWith(line));
  assert.match(failed, /data-history-streamers-scope="window"/);
  assert.match(failed, /Could not load every streamer: HTTP 500\. Try Refresh\./);
  assert.deepEqual(linkedStreamers(failed), []);

  // The message is escaped, and its own full stop isn't doubled.
  const escaped = allStreamersBoxHtml({ error: '<b>busy</b>' }, format, '');
  assert.doesNotMatch(escaped, /<b>/);
  assert.match(escaped, /Could not load every streamer: &lt;b&gt;busy&lt;\/b&gt;\. Try Refresh\./);
  assert.match(
    allStreamersBoxHtml({ error: 'History is busy.' }, format, ''),
    /: History is busy\. Try Refresh\./,
  );
});

test('the list of every streamer is read only when it is needed', () => {
  const now = 1_000_000_000;
  const fresh = { payload: everyone, fetchedAt: now - 60000 };
  const old = { payload: everyone, fetchedAt: now - ALL_STREAMERS_MAX_AGE_MS };

  assert.equal(ALL_STREAMERS_MAX_AGE_MS, 5 * 60 * 1000);
  // Never for the window's list.
  assert.equal(allStreamersFetchNeeded('window', null, true, now), false);
  // Refresh, a scope switch or another selection change reads it at once.
  assert.equal(allStreamersFetchNeeded('all', fresh, true, now), true);
  // A timed refresh reuses a fresh copy ...
  assert.equal(allStreamersFetchNeeded('all', fresh, false, now), false);
  // ... but reads it when there is none (a failed read isn't kept) or the
  // copy is five minutes old.
  assert.equal(allStreamersFetchNeeded('all', null, false, now), true);
  assert.equal(allStreamersFetchNeeded('all', old, false, now), true);
});

test('a delete makes the next refresh read every streamer again', () => {
  // A delete on the Points tab while History is hidden: showHistory()'s
  // refresh is a timed one, so a kept copy would still list the streamer.
  const now = 1_000_000_000;
  const s = {
    loadedAt: now,
    loadedKey: '30||watch||all',
    allStreamers: { payload: everyone, fetchedAt: now },
  };
  assert.equal(allStreamersFetchNeeded('all', s.allStreamers, false, now), false);

  markHistoryStale(s);

  assert.equal(s.loadedAt, 0);
  assert.equal(s.loadedKey, '');
  assert.equal(s.allStreamers, null);
  assert.equal(allStreamersFetchNeeded('all', s.allStreamers, false, now), true);
});
