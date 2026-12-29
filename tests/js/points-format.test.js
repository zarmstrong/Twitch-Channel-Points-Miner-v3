'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '..', '..', 'assets', 'script.js'), 'utf8');

// Load the actual chart options without starting the page or drawing a chart.
function pointsPage(locale) {
  const page = {
    dateFormat: 'dd/mm/yyyy',
    Intl: {
      NumberFormat: class extends Intl.NumberFormat {
        constructor(_default, options) { super(locale, options); }
      },
    },
  };
  const start = script.indexOf('function toApexDateFormat(');
  const end = script.indexOf('var chart = new ApexCharts');
  assert.ok(start >= 0 && end > start);
  vm.runInNewContext(script.slice(start, end), page);
  return page;
}

test('Points groups balances by locale without coercing missing values', () => {
  const { formatPoints } = pointsPage('en-US');
  assert.equal(formatPoints(1318809), '1,318,809');
  assert.equal(pointsPage('de-DE').formatPoints(1318809), '1.318.809');
  assert.equal(formatPoints(0), '0');
  assert.equal(formatPoints(null), '');
  assert.equal(formatPoints('unknown'), 'unknown');
  assert.equal(formatPoints(1000.25), '1,000.25');
});

test('the Points axis labels fractional ticks at their position when zoomed', () => {
  const axis = pointsPage('en-US').options.yaxis;
  assert.equal(axis.tickAmount, 5);
  const format = axis.labels.formatter;
  assert.equal(format(1318809), '1,318,809');
  assert.equal(format(102.00000000000003), '102');
  assert.equal(pointsPage('de-DE').options.yaxis.labels.formatter(1318809.5), '1.318.809,5');

  // ApexCharts 3.42 tick positions for one- and three-point spans and a zoom to 100-102.
  assert.deepEqual([99.95, 100.17, 100.39, 100.61, 100.83, 101.05].map(format),
    ['100', '100.2', '100.4', '100.6', '100.8', '101.1']);
  assert.deepEqual([100, 100.4, 100.8, 101.2, 101.6, 102].map(format),
    ['100', '100.4', '100.8', '101.2', '101.6', '102']);
  assert.deepEqual([99.2, 100, 100.8, 101.6, 102.4, 103.2].map(format),
    ['99.2', '100', '100.8', '101.6', '102.4', '103.2']);
});

test('Currently watching omits a missing balance but shows a real zero', () => {
  const page = pointsPage('en-US');
  const lines = [];
  page.$ = selector => selector === '#now-watching-list'
    ? { empty() {}, append(line) { lines.push(line.value); } }
    : { text(value) { this.value = value; } };
  const start = script.indexOf('function renderNowWatching(');
  const end = script.indexOf('\nfunction getNowWatching(', start);
  assert.ok(start >= 0 && end > start);
  vm.runInNewContext(script.slice(start, end), page);
  page.renderNowWatching([
    { username: 'alice', channel_points: null },
    { username: 'bob', reason: 'streak', channel_points: 0 },
    { username: 'carol', channel_points: 12345 },
  ]);
  assert.deepEqual(lines, [
    'Currently watching alice for points',
    'Currently watching bob for watch streak (0)',
    'Currently watching carol for points (12,345)',
  ]);
});
