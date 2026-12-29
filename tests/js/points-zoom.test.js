'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '..', '..', 'assets', 'script.js'), 'utf8');

test('Points resets zoom when the displayed streamer changes, even after a hidden update', async () => {
  let hidden = false;
  const calls = [];
  const page = {
    chartRendered: true,
    renderedPointsStreamer: null,
    currentStreamer: 'alice.json',
    pointSeries: [],
    options: { title: {} },
    $: () => ({ is: () => hidden }),
    updateAnnotations() {},
    chart: {
      resetSeries() { calls.push('reset'); },
      async updateOptions() {},
      async updateSeries(series) { calls.push(series[0].name); },
    },
  };
  const start = script.indexOf('\nfunction renderPointsChart(');
  assert.notEqual(start, -1);
  vm.runInNewContext(script.slice(start, script.indexOf('\nfunction ', start + 1)), page);

  async function render() {
    page.renderPointsChart();
    await new Promise(resolve => setImmediate(resolve));
  }

  await render();
  await render();
  hidden = true;
  page.currentStreamer = 'bob.json';
  await render();
  assert.deepEqual(calls, ['alice', 'alice']);
  hidden = false;
  await render();
  await render();
  assert.deepEqual(calls, ['alice', 'alice', 'reset', 'bob', 'bob']);
});
