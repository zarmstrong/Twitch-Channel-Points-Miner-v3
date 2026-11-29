'use strict';

// Every actions/github-script step retries failed GitHub API calls, so a
// single 5xx (such as a GraphQL 504) doesn't fail a release, nightly or
// issue-labelling run. Calls that can't be repeated safely opt out in the
// scripts with `request: { retries: 0 }`.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const WORKFLOWS = path.join(__dirname, '..', 'workflows');
const RETRIES = 3;

function githubScriptSteps(text) {
  const lines = text.split('\n');
  const steps = [];
  lines.forEach((line, index) => {
    const uses = line.match(/^(\s*)(?:- )?uses:\s*actions\/github-script@/);
    if (!uses) return;
    // The step's keys sit at this indent; the step ends at the next line
    // indented less than that, or at the next step's "- ".
    const indent = uses[1].length + (line.trimStart().startsWith('- ') ? 2 : 0);
    let start = index;
    while (start > 0 && !/^\s*- /.test(lines[start])) start -= 1;
    let end = index + 1;
    while (end < lines.length) {
      const next = lines[end];
      if (next.trim() !== '') {
        const nextIndent = next.length - next.trimStart().length;
        if (nextIndent < indent || (nextIndent === indent - 2 && next.trimStart().startsWith('- '))) break;
      }
      end += 1;
    }
    steps.push({ line: index + 1, indent, body: lines.slice(start, end) });
  });
  return steps;
}

function retriesOf(step) {
  const withAt = step.body.findIndex(
    (line) => line.trim() === 'with:' && line.length - line.trimStart().length === step.indent,
  );
  if (withAt === -1) return null;
  for (const line of step.body.slice(withAt + 1)) {
    const indent = line.length - line.trimStart().length;
    if (line.trim() !== '' && indent <= step.indent) break;
    const match = line.match(/^\s*retries:\s*(\d+)\s*$/);
    if (match && indent === step.indent + 2) return Number(match[1]);
  }
  return null;
}

const files = fs.readdirSync(WORKFLOWS).filter((name) => /\.ya?ml$/.test(name));

test('the workflows have github-script steps to check', () => {
  const total = files.reduce(
    (count, name) => count + githubScriptSteps(fs.readFileSync(path.join(WORKFLOWS, name), 'utf8')).length,
    0,
  );
  assert.ok(total >= 10, `found only ${total} github-script steps`);
});

for (const name of files) {
  const steps = githubScriptSteps(fs.readFileSync(path.join(WORKFLOWS, name), 'utf8'));
  for (const step of steps) {
    test(`${name}:${step.line} retries failed API calls`, () => {
      assert.equal(retriesOf(step), RETRIES);
    });
  }
}

test('a step without retries is caught', () => {
  const [step] = githubScriptSteps([
    'jobs:',
    '  x:',
    '    steps:',
    '      - name: Example',
    '        uses: actions/github-script@v9',
    '        with:',
    '          script: |',
    '            retries: 3',
    '      - name: Next',
    '        with:',
    '          retries: 3',
  ].join('\n'));
  // A "retries:" line inside the script, or in the next step, doesn't count.
  assert.equal(retriesOf(step), null);
});

test('a step that sets retries passes', () => {
  const [step] = githubScriptSteps([
    '      - name: Example',
    '        uses: actions/github-script@v9',
    '        env:',
    '          A: b',
    '        with:',
    '          retries: 3',
    '          script: |',
    '            await run();',
  ].join('\n'));
  assert.equal(retriesOf(step), 3);
});
