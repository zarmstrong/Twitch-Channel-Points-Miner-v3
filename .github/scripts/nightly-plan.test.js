'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { planNightly, publishDecision } = require('./nightly-plan');

const SHA = 'a'.repeat(40);
const OLD = 'b'.repeat(40);

function notFound(status = 404) {
  const error = new Error('Not Found');
  error.status = status;
  return error;
}

// `tags` maps tag names to the commits they point to. `runs` is what the
// Tests workflow reports for the commit, newest first.
const ZIP = { name: 'TwitchChannelPointsMiner-Portable-nightly.zip', state: 'uploaded' };

function publishingNote(sha) {
  return `<!-- nightly-publishing:start ${sha} 100 -->\n> note\n<!-- nightly-publishing:end -->\n\nOlder notes.`;
}

// `ahead` lists the commits and branches that already contain the commit
// being built; by default it is on master.
// `nightlyAssets` is what the published nightly release holds, or null when
// there is no published nightly release; `nightlyBody` is its notes.
// `tags` is also the repository's tag list; `listed` is what listReleases
// reports; `releases` are the tags with a published full release.
function fakeGithub({
  tags = { '3.22.0': OLD }, runs = [{ status: 'completed', conclusion: 'success' }],
  calls = [], ahead = ['master'], nightlyAssets = [ZIP], nightlyBody, listed = [],
  releases = Object.keys(tags).filter((name) => name !== 'nightly'),
} = {}) {
  // By default, the finished notes of the build the tag is on.
  const body = nightlyBody ?? `Notes.\n<!-- nightly-published: ${tags.nightly || OLD} 100 -->\n`;
  return {
    paginate: async (method, params, map) => {
      const response = await method(params);
      return map ? map(response) : response.data;
    },
    rest: {
      repos: {
        getReleaseByTag: async ({ tag }) => {
          calls.push(['release', tag]);
          if (releases.includes(tag)) return { data: { tag_name: tag, draft: false, prerelease: false } };
          if (tag !== 'nightly' || !nightlyAssets) throw notFound();
          return { data: { id: 1, tag_name: tag, body, assets: nightlyAssets } };
        },
        compareCommitsWithBasehead: async ({ basehead }) => {
          calls.push(['compare', basehead]);
          const head = basehead.split('...')[1];
          return { data: { status: ahead.includes(head) ? 'ahead' : 'behind' } };
        },
        getCommit: async ({ ref }) => {
          calls.push(['commit', ref]);
          const tag = ref.replace(/^tags\//, '');
          if (!ref.startsWith('tags/') || !tags[tag]) throw notFound(422);
          return { data: { sha: tags[tag] } };
        },
        listTags: async () => {
          calls.push(['tags']);
          return { data: Object.keys(tags).map((name) => ({ name })) };
        },
        listReleases: async () => {
          calls.push(['list']);
          return { data: listed };
        },
      },
      actions: {
        listWorkflowRuns: async (input) => {
          calls.push(['runs', input]);
          return { data: { workflow_runs: runs } };
        },
      },
    },
  };
}

async function plan({ eventName = 'schedule', ref = 'refs/heads/master', github, ...options } = {}) {
  const outputs = {};
  const messages = [];
  const result = await planNightly({
    github: github || fakeGithub(),
    context: { repo: { owner: 'o', repo: 'r' }, eventName, ref, runId: 300 },
    core: {
      setOutput: (name, value) => { outputs[name] = value; },
      notice: (message) => messages.push(['notice', message]),
      warning: (message) => messages.push(['warning', message]),
    },
    sha: SHA,
    hasDockerCredentials: true,
    ...options,
  });
  return { result, outputs, messages };
}

test('a scheduled run on master builds and publishes new commits', async () => {
  const calls = [];
  const { outputs } = await plan({ github: fakeGithub({ calls }) });
  assert.deepEqual(outputs, { build: 'true', publish: 'true', release_tag: '3.22.0' });
  const runs = calls.find(([kind]) => kind === 'runs')[1];
  assert.deepEqual(
    { workflow: runs.workflow_id, sha: runs.head_sha, event: runs.event },
    { workflow: 'tests.yml', sha: SHA, event: 'push' },
  );
});

test('nothing is built when the last nightly was made from this commit', async () => {
  const github = fakeGithub({ tags: { '3.22.0': OLD, nightly: SHA } });
  const { outputs, messages } = await plan({ github });
  assert.deepEqual(outputs, { build: 'false', publish: 'false', release_tag: '3.22.0' });
  assert.match(messages.at(-1)[1], /last nightly build was already made/);
});

test('an unchanged commit is built again when its nightly release is incomplete', async () => {
  const incomplete = [
    null,
    [],
    [{ name: 'something-else.zip', state: 'uploaded' }],
    [{ ...ZIP, state: 'starter' }],
  ];
  for (const nightlyAssets of incomplete) {
    const github = fakeGithub({ tags: { '3.22.0': OLD, nightly: SHA }, nightlyAssets });
    const { outputs } = await plan({ github });
    assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
  }
});

test('a tag on the commit is not a finished build unless the notes name it', async () => {
  // The first step created the missing tag, then failed before it recorded
  // anything: the notes and the download are the previous build's.
  const body = `Notes.\n<!-- nightly-published: ${OLD} 100 -->\n`;
  const github = fakeGithub({ tags: { '3.22.0': OLD, nightly: SHA }, nightlyBody: body });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a latest release with no tag to compare with fails the plan', async () => {
  // Listed, then deleted before its commit was read. A skip would leave
  // every scheduled run green while nightly stops updating.
  const github = fakeGithub({ tags: { nightly: OLD } });
  github.rest.repos.listTags = async () => ({ data: [{ name: '3.22.0' }, { name: 'nightly' }] });
  const outputs = {};
  await assert.rejects(
    planNightly({
      github,
      context: { repo: { owner: 'o', repo: 'r' }, eventName: 'schedule', ref: 'refs/heads/master', runId: 300 },
      core: { setOutput: (name, value) => { outputs[name] = value; }, notice() {}, warning() {} },
      sha: SHA,
      hasDockerCredentials: true,
    }),
    /The tag of release 3\.22\.0 can't be found/,
  );
  // The workflow's later jobs need `build` to be 'true'; it was never set.
  assert.equal(outputs.build, undefined);
});

test('master on a version tag whose release was never published is published', async () => {
  // Release Please pushed the tag, then failed before publishing the release.
  for (const releases of [[], ['3.22.0-draft']]) {
    const github = fakeGithub({ tags: { '3.22.0': SHA, nightly: OLD }, releases });
    const { outputs } = await plan({ github });
    assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
  }
  const draft = fakeGithub({ tags: { '3.22.0': SHA, nightly: OLD } });
  const { getReleaseByTag } = draft.rest.repos;
  draft.rest.repos.getReleaseByTag = async (input) => (
    input.tag === '3.22.0'
      ? { data: { tag_name: '3.22.0', draft: false, prerelease: true } }
      : getReleaseByTag(input)
  );
  const { outputs } = await plan({ github: draft });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a release without the nightly tag or the finished notes is no finished build', async () => {
  const github = fakeGithub({ tags: { '3.22.0': SHA }, nightlyBody: 'Notes written by hand.' });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a published release whose tag was deleted still stops older builds', async () => {
  // 3.23.0 is published, but its tag is gone: comparing with 3.22.0 instead
  // would let a build older than 3.23.0 through.
  const github = fakeGithub({
    tags: { '3.22.0': OLD, nightly: OLD },
    listed: [{ tag_name: '3.23.0', draft: false, prerelease: false }],
  });
  await assert.rejects(plan({ github, force: true }), /The tag of release 3\.23\.0 can't be found/);
  // A draft doesn't count.
  const draft = fakeGithub({
    tags: { '3.22.0': OLD, nightly: OLD },
    listed: [{ tag_name: '3.23.0', draft: true, prerelease: false }],
  });
  assert.equal((await plan({ github: draft })).outputs.release_tag, '3.22.0');
});

test('a hand-made version tag on an old commit does not hide the latest full release', async () => {
  // 3.23.0 is published and contains this commit; someone tagged an older
  // commit 99.0.0 without making a release.
  const RELEASED = 'c'.repeat(40);
  const github = fakeGithub({
    tags: { '3.23.0': RELEASED, '99.0.0': OLD, nightly: OLD },
    ahead: ['master', RELEASED],
    releases: ['3.23.0'],
    listed: [{ tag_name: '3.23.0', draft: false, prerelease: false }],
  });
  const { outputs, messages } = await plan({ github, force: true });
  assert.deepEqual([outputs.build, outputs.publish, outputs.release_tag], ['false', 'false', '99.0.0']);
  assert.match(messages.at(-1)[1], /release 3\.23\.0 \(c{40}\) already contains a{40}/);
});

test('a version on Docker without a GitHub release is checked even under a higher unused tag', async () => {
  // 3.22.0 is the only GitHub release; 3.23.0 was published to Docker from
  // its tag alone and contains this commit; 99.0.0 was made by hand on an
  // old commit.
  const RELEASED = 'c'.repeat(40);
  const github = fakeGithub({
    tags: { '3.22.0': OLD, '3.23.0': RELEASED, '99.0.0': OLD, nightly: OLD },
    ahead: ['master', RELEASED],
    releases: ['3.22.0'],
    listed: [{ tag_name: '3.22.0', draft: false, prerelease: false }],
  });
  const { outputs, messages } = await plan({ github, force: true });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
  assert.match(messages.at(-1)[1], /release 3\.23\.0 \(c{40}\) already contains a{40}/);
});

test('a finished nightly of an unchanged master skips without reading release tags', async () => {
  // Nothing to publish, so a deleted release tag doesn't fail this run.
  const github = fakeGithub({ tags: { nightly: SHA } });
  github.rest.repos.listTags = async () => ({ data: [{ name: '3.22.0' }, { name: 'nightly' }] });
  const { outputs, messages } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
  assert.match(messages.at(-1)[1], /already made from a{40}/);
});

test('nothing is built when master is exactly the latest release', async () => {
  const github = fakeGithub({ tags: { '3.22.0': SHA, nightly: OLD } });
  const { outputs, messages } = await plan({ github });
  assert.equal(outputs.build, 'false');
  assert.match(messages.at(-1)[1], /is release 3\.22\.0/);
});

test('force builds an unchanged commit again', async () => {
  for (const tags of [{ '3.22.0': OLD, nightly: SHA }, { '3.22.0': SHA }]) {
    const { outputs } = await plan({
      eventName: 'workflow_dispatch', publishRequested: true, force: true, github: fakeGithub({ tags }),
    });
    assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
  }
});

test('a re-run of an earlier night never moves nightly backwards', async () => {
  const NEWER = 'c'.repeat(40);
  for (const force of [false, true]) {
    const calls = [];
    const github = fakeGithub({ tags: { '3.22.0': OLD, nightly: NEWER }, ahead: ['master', NEWER], calls });
    const { outputs, messages } = await plan({ github, force });
    assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
    assert.match(messages.at(-1)[1], /a newer nightly build \(c{40}\) is published or being published/);
    assert.deepEqual(
      calls.filter(([kind]) => kind === 'compare').map(([, basehead]) => basehead),
      [`${SHA}...master`, `${SHA}...${NEWER}`],
    );
  }
});

test('a commit that is no longer on master is never published', async () => {
  // A re-run of a run started before master's history was rewritten.
  const { outputs, messages } = await plan({ force: true, github: fakeGithub({ ahead: [] }) });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
  assert.match(messages.at(-1)[1], /a{40} is not on master any more/);
});

test('a forced run does not rebuild a commit a later run already published', async () => {
  // A re-run of an earlier forced run keeps its inputs and its run id.
  const body = `Notes.\n<!-- nightly-published: ${SHA} 400 -->\n`;
  const github = fakeGithub({ tags: { '3.22.0': OLD, nightly: SHA }, nightlyBody: body });
  const { outputs, messages } = await plan({
    eventName: 'workflow_dispatch', publishRequested: true, force: true, github,
  });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
  assert.match(messages.at(-1)[1], /run 400, started later, has published or is publishing a{40}/);
});

test('a newer build that another run started publishing is not overtaken', async () => {
  // That run pushed its Docker image and failed before it moved the tag.
  const NEWER = 'c'.repeat(40);
  const github = fakeGithub({
    tags: { '3.22.0': OLD, nightly: OLD }, ahead: ['master', NEWER], nightlyBody: publishingNote(NEWER),
  });
  const { outputs } = await plan({ github, force: true });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
});

test('a build whose publishing did not finish is published again', async () => {
  // The tag and an older download are in place, as after a forced rebuild
  // that pushed its Docker image and then failed.
  const github = fakeGithub({
    tags: { '3.22.0': OLD, nightly: SHA }, nightlyBody: publishingNote(SHA),
  });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('an unfinished build is finished even when master is exactly the latest release', async () => {
  const github = fakeGithub({
    tags: { '3.22.0': SHA, nightly: OLD }, nightlyBody: publishingNote(OLD),
  });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a re-run from before a release never publishes a commit the release contains', async () => {
  // The commit being built is older than 3.23.0, whose tag contains it.
  const RELEASED = 'c'.repeat(40);
  for (const force of [false, true]) {
    const github = fakeGithub({
      tags: { '3.23.0': RELEASED, nightly: OLD }, ahead: ['master', RELEASED],
    });
    const { outputs, messages } = await plan({ github, force });
    assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
    assert.match(messages.at(-1)[1], /release 3\.23\.0 \(c{40}\) already contains a{40}/);
  }
  // Even when a build it began has not finished.
  const unfinished = fakeGithub({
    tags: { '3.23.0': RELEASED, nightly: OLD }, ahead: ['master', RELEASED],
    nightlyBody: publishingNote(SHA),
  });
  const { outputs } = await plan({ github: unfinished });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
});

test('a commit newer than the latest release is published', async () => {
  // 3.22.0's tag is on OLD, which this commit contains, not the other way round.
  const { outputs } = await plan({ github: fakeGithub({ ahead: ['master'] }) });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('master at the latest release is published when no published nightly with its download is seen', async () => {
  // A draft (invisible to the plan, note included), no release yet, or a
  // release without its download.
  for (const nightlyAssets of [null, [], [{ ...ZIP, state: 'starter' }]]) {
    const github = fakeGithub({ tags: { '3.22.0': SHA, nightly: OLD }, nightlyAssets });
    const { outputs } = await plan({ github });
    assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
  }
});

test('the latest release is the highest plain version tag, as for Docker', async () => {
  const github = fakeGithub({
    tags: {
      '3.22.0': OLD, '3.9.0': OLD, nightly: OLD, 'v9.0.0': OLD, '3.23.0-rc.1': OLD, '03.30.0': OLD,
    },
  });
  const { outputs } = await plan({ github });
  assert.deepEqual(outputs, { build: 'true', publish: 'true', release_tag: '3.22.0' });
});

test('master at the latest release is published when the tag and the notes disagree', async () => {
  // The first step re-created a missing tag at the release commit, then
  // failed before it recorded anything. The old download is still there.
  const github = fakeGithub({
    tags: { '3.22.0': SHA, nightly: SHA },
    nightlyBody: `Notes.\n<!-- nightly-published: ${OLD} 100 -->\n`,
  });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a draft nightly release is never a complete build', async () => {
  const github = fakeGithub({
    tags: { '3.22.0': OLD, nightly: SHA },
    nightlyAssets: null,
    listed: [{ id: 3, tag_name: 'nightly', draft: true, body: 'Notes.', assets: [ZIP] }],
  });
  const { outputs } = await plan({ github });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'true']);
});

test('a commit whose tests did not pass is never published, even when forced', async () => {
  const cases = [
    [[{ status: 'completed', conclusion: 'failure' }], /is failure/],
    [[{ status: 'in_progress', conclusion: null }], /is in_progress/],
    [[], /is missing/],
  ];
  for (const [runs, expected] of cases) {
    const { outputs, messages } = await plan({ force: true, github: fakeGithub({ runs }) });
    assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
    assert.equal(messages[0][0], 'warning');
    assert.match(messages[0][1], expected);
  }
});

test('the first nightly and the first release need no existing tags', async () => {
  const { outputs } = await plan({ github: fakeGithub({ tags: {} }) });
  assert.deepEqual(outputs, { build: 'true', publish: 'true', release_tag: '' });
});

test('a manual run is a dry run unless publishing is requested', async () => {
  const calls = [];
  const { outputs, messages } = await plan({
    eventName: 'workflow_dispatch', github: fakeGithub({ calls, runs: [] }),
  });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'false']);
  assert.match(messages[0][1], /^Dry run: .*not requested/);
  // A dry run doesn't depend on the tests or on what was built before. It
  // only lists tags and releases, for the latest release its notes would
  // compare with.
  assert.deepEqual(calls, [['tags'], ['list']]);
});

test('a pull request run is always a dry run', async () => {
  const { outputs } = await plan({
    eventName: 'pull_request', ref: 'refs/pull/7/merge', publishRequested: true,
  });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'false']);
});

test('a manual run from another branch never publishes', async () => {
  const { outputs, messages } = await plan({
    eventName: 'workflow_dispatch', ref: 'refs/heads/feature', publishRequested: true,
  });
  assert.deepEqual([outputs.build, outputs.publish], ['true', 'false']);
  assert.match(messages[0][1], /only refs\/heads\/master is published/);
});

test('without Docker Hub credentials a scheduled run does nothing', async () => {
  const { outputs, messages } = await plan({ hasDockerCredentials: false });
  assert.deepEqual([outputs.build, outputs.publish], ['false', 'false']);
  assert.match(messages[0][1], /^Nothing to do: Docker Hub credentials/);
  const manual = await plan({
    eventName: 'workflow_dispatch', publishRequested: true, hasDockerCredentials: false,
  });
  assert.deepEqual([manual.outputs.build, manual.outputs.publish], ['true', 'false']);
});

test('an API failure is not mistaken for a missing tag or release', async () => {
  const github = fakeGithub();
  github.rest.repos.getCommit = async () => { throw notFound(500); };
  await assert.rejects(plan({ github }), /Not Found/);
  const broken = fakeGithub();
  broken.rest.repos.listTags = async () => { throw notFound(503); };
  await assert.rejects(plan({ github: broken }), /Not Found/);
});

test('publishing needs the schedule or a request, master, and credentials', () => {
  const base = {
    eventName: 'schedule', ref: 'refs/heads/master', publishRequested: false, hasDockerCredentials: true,
  };
  assert.equal(publishDecision(base).publish, true);
  assert.equal(publishDecision({ ...base, eventName: 'push' }).publish, false);
  assert.equal(publishDecision({ ...base, eventName: 'workflow_dispatch' }).publish, false);
  assert.equal(
    publishDecision({ ...base, eventName: 'workflow_dispatch', publishRequested: true }).publish,
    true,
  );
});
