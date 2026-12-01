'use strict';

// Every actions/github-script step, in a workflow or a composite action under
// .github/actions, retries failed GitHub API calls, so a
// single 5xx (such as a GraphQL 504) doesn't fail a release, nightly or
// issue-labelling run. Calls that can't be repeated safely opt out in the
// scripts with `request: { retries: 0 }`.
//
// The exception is a step that runs a script from a release tag: an older
// tag's script has no opt-outs, so retrying would repeat its writes.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const GITHUB_DIR = path.join(__dirname, '..');
const RETRIES = 3;
// Steps that run a release tag's script, by file (relative to .github) and
// step name.
const NO_RETRIES = new Set(['workflows/release-please.yml/Close issues included in the release']);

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
    const name = lines[start].match(/^\s*- name:\s*(.+?)\s*$/);
    steps.push({ line: index + 1, indent, name: name && name[1], body: lines.slice(start, end) });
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

// Workflows, plus each composite action's action.yml.
function yamlFiles() {
  const yaml = (name) => /\.ya?ml$/.test(name);
  const workflows = fs.readdirSync(path.join(GITHUB_DIR, 'workflows'))
    .filter(yaml)
    .map((name) => `workflows/${name}`);
  const actionsDir = path.join(GITHUB_DIR, 'actions');
  const actions = fs.existsSync(actionsDir)
    ? fs.readdirSync(actionsDir, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .flatMap((entry) => ['action.yml', 'action.yaml']
        .filter((name) => fs.existsSync(path.join(actionsDir, entry.name, name)))
        .map((name) => `actions/${entry.name}/${name}`))
    : [];
  return [...workflows, ...actions];
}

const files = yamlFiles();
const read = (name) => fs.readFileSync(path.join(GITHUB_DIR, name), 'utf8');

test('the workflows have github-script steps to check', () => {
  const total = files.reduce(
    (count, name) => count + githubScriptSteps(read(name)).length,
    0,
  );
  assert.ok(total >= 10, `found only ${total} github-script steps`);
});

const exempted = new Set();
for (const name of files) {
  const steps = githubScriptSteps(read(name));
  for (const step of steps) {
    const key = `${name}/${step.name}`;
    if (NO_RETRIES.has(key)) {
      exempted.add(key);
      test(`${name}:${step.line} runs a release tag's script and doesn't retry`, () => {
        assert.equal(retriesOf(step), null);
      });
    } else {
      test(`${name}:${step.line} retries failed API calls`, () => {
        assert.equal(retriesOf(step), RETRIES);
      });
    }
  }
}

test('composite actions are checked too', () => {
  assert.ok(
    files.some((name) => name.startsWith('actions/')),
    `no composite action found among ${files.join(', ')}`,
  );
});

test('every step that runs a release tag\'s script is still there', () => {
  assert.deepEqual([...exempted].sort(), [...NO_RETRIES].sort());
});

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
