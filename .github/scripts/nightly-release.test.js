'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {
  NIGHTLY_ASSET,
  assertPublishing,
  beginPublishing,
  finishPublishing,
  isComplete,
  latestReleaseTag,
  nightlyState,
  releaseTags,
  publishingCommit,
  releaseNotes,
} = require('./nightly-release');

// Three commits on master, oldest first.
const [C1, C2, C3] = ['1', '2', '3'].map((digit) => digit.repeat(40));
const HISTORY = [C1, C2, C3];
const ZIP = { name: NIGHTLY_ASSET, state: 'uploaded' };

function apiError(status) {
  const error = new Error(`HTTP ${status}`);
  error.status = status;
  return error;
}

// A repository whose tags and nightly release the functions really change,
// so a test can run publishing steps one after another, as jobs would.
// `latest` is the latest full release, as [tag, commit], or null; `others`
// are the other releases listReleases reports, drafts included, and
// `tagNames` other tags.
function fakeRepository({
  tag = null, release = null, latest = null, others = [], tagNames = [],
} = {}) {
  const repository = { tag, release, latest, others, tagNames, calls: [] };
  repository.github = {
    paginate: async (method, params, map) => {
      const response = await method(params);
      return map ? map(response) : response.data;
    },
    rest: {
      repos: {
        getCommit: async ({ ref }) => {
          if (repository.latest && ref === `tags/${repository.latest[0]}`) {
            // A release whose tag was deleted.
            if (!repository.latest[1]) throw apiError(422);
            return { data: { sha: repository.latest[1] } };
          }
          if (ref !== 'tags/nightly' || !repository.tag) throw apiError(422);
          return { data: { sha: repository.tag } };
        },
        listTags: async () => ({
          data: [repository.tag && 'nightly', repository.latest?.[0], ...repository.tagNames]
            .filter(Boolean)
            .map((name) => ({ name })),
        }),
        listReleases: async () => ({
          data: structuredClone([repository.release, ...repository.others].filter(Boolean)),
        }),
        compareCommitsWithBasehead: async ({ basehead }) => {
          const [base, head] = basehead.split('...');
          const from = HISTORY.indexOf(base);
          const to = HISTORY.indexOf(head === 'master' ? HISTORY.at(-1) : head);
          // A commit outside master's history shares none of it.
          if (from < 0 || to < 0) return { data: { status: 'diverged' } };
          return { data: { status: from <= to ? 'ahead' : 'behind' } };
        },
        // GitHub never returns a draft here.
        getReleaseByTag: async ({ tag: name }) => {
          if (name !== 'nightly' || !repository.release || repository.release.draft) {
            throw apiError(404);
          }
          return { data: structuredClone(repository.release) };
        },
        createRelease: async (input) => {
          repository.calls.push(['create', input]);
          // Even a draft holds the tag name.
          if (repository.release) throw apiError(422);
          repository.release = { id: 7, assets: [], ...input };
          // GitHub creates the tag with the release when it doesn't exist.
          if (!repository.tag) repository.tag = input.target_commitish;
        },
        updateRelease: async ({ release_id: id, ...input }) => {
          repository.calls.push(['update', input]);
          assert.equal(id, repository.release.id);
          Object.assign(repository.release, input);
          // Publishing a draft creates its tag when it is missing.
          if (input.draft === false && !repository.tag) repository.tag = input.target_commitish;
        },
      },
      git: {
        updateRef: async ({ ref, sha, force }) => {
          repository.calls.push(['move', sha]);
          assert.deepEqual([ref, force], ['tags/nightly', true]);
          if (!repository.tag) throw apiError(422);
          repository.tag = sha;
        },
        createRef: async ({ ref, sha }) => {
          repository.calls.push(['tag', sha]);
          assert.equal(ref, 'refs/tags/nightly');
          if (repository.tag) throw apiError(422);
          repository.tag = sha;
        },
      },
    },
  };
  return repository;
}

// Each test's steps belong to workflow run 100 unless it says otherwise.
function run(step, repository, sha, { runId = 100, ...extra } = {}) {
  const failures = [];
  return step({
    github: repository.github,
    context: { repo: { owner: 'o', repo: 'r' }, serverUrl: 'https://github.com', runId },
    core: { setFailed: (message) => failures.push(message), info() {} },
    sha,
    ...extra,
  }).then((ok) => ({ ok, failures }));
}

const DETAILS = {
  version: '3.22.0+nightly.20261119.2222222', date: '20261119', releaseTag: '3.22.0', image: 'ns/miner',
};

// What nightly.yml does between the first and the last step.
function upload(repository) {
  repository.release.assets = [ZIP];
}

async function publish(repository, sha, runId = 100) {
  assert.equal((await run(beginPublishing, repository, sha, { runId })).ok, true);
  assert.equal((await run(assertPublishing, repository, sha, { runId })).ok, true);
  upload(repository);
  assert.equal((await run(finishPublishing, repository, sha, { ...DETAILS, runId })).ok, true);
}

async function state(repository) {
  return nightlyState(repository.github, 'o', 'r');
}

test('the first nightly build creates the release as a prerelease and finishes complete', async () => {
  const repository = fakeRepository();
  await publish(repository, C2);

  const created = repository.calls.find(([kind]) => kind === 'create')[1];
  assert.deepEqual(
    [created.tag_name, created.prerelease, created.draft, created.make_latest],
    ['nightly', true, false, 'false'],
  );
  assert.equal(repository.tag, C2);
  assert.equal(repository.release.name, `Nightly build ${DETAILS.version}`);
  assert.equal(publishingCommit(repository.release), null);
  assert.equal(isComplete(await state(repository), C2), true);
});

test('a later build keeps the old notes under the note until it finishes', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  const finished = repository.release.body;

  await run(beginPublishing, repository, C2);
  assert.equal(publishingCommit(repository.release), C2);
  assert.ok(repository.release.body.endsWith(finished));
  assert.equal(repository.tag, C1);
  // Not complete for either commit while the note is there.
  assert.equal(isComplete(await state(repository), C1), false);
  assert.equal(isComplete(await state(repository), C2), false);

  upload(repository);
  await run(finishPublishing, repository, C2, DETAILS);
  assert.equal(repository.tag, C2);
  assert.doesNotMatch(repository.release.body, /nightly-publishing/);
  assert.match(repository.release.body, new RegExp(`commit/${C2}`));
});

test('every release write keeps it a prerelease that is never latest', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  await publish(repository, C2);
  const writes = repository.calls.filter(([kind]) => kind === 'create' || kind === 'update');
  assert.equal(writes.length, 4);
  for (const [, input] of writes) {
    assert.deepEqual([input.prerelease, input.make_latest], [true, 'false']);
  }
});

test('a re-run of an older run cannot publish over a newer finished build', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // Run A (C2) began and failed; run B (C3) then published completely.
  await run(beginPublishing, repository, C2);
  await publish(repository, C3);

  // "Re-run failed jobs" on A re-runs only its publishing jobs.
  const rerun = await run(assertPublishing, repository, C2);
  assert.equal(rerun.ok, false);
  assert.match(rerun.failures[0], /doesn't record this run as publishing 2{40}/);
  // "Re-run all jobs" on A starts publishing again.
  const restart = await run(beginPublishing, repository, C2);
  assert.equal(restart.ok, false);
  assert.match(restart.failures[0], /newer nightly build \(3{40}\)/);
  assert.equal(repository.tag, C3);
  assert.equal(isComplete(await state(repository), C3), true);
});

test('a re-run of an older run cannot publish over a newer build that failed part-way', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // Run A (C2) began and failed. Run B (C3) pushed its Docker image and
  // failed before it moved the tag, which is still on C1.
  await run(beginPublishing, repository, C2);
  await run(beginPublishing, repository, C3);
  assert.equal(repository.tag, C1);

  for (const step of [assertPublishing, beginPublishing]) {
    const rerun = await run(step, repository, C2);
    assert.equal(rerun.ok, false);
    assert.match(rerun.failures[0], /3{40}/);
  }
  const finish = await run(finishPublishing, repository, C2, DETAILS);
  assert.equal(finish.ok, false);
  assert.equal(publishingCommit(repository.release), C3);
  // B's own re-run still goes through.
  assert.equal((await run(assertPublishing, repository, C3)).ok, true);
});

test('a failed job re-run after its commit left master publishes nothing', async () => {
  // Run 100 recorded C3 and its Docker job failed. Master's history was
  // then rewritten without C3, and the failed jobs were re-run.
  const repository = fakeRepository();
  await run(beginPublishing, repository, C3);
  HISTORY.pop();
  try {
    const rerun = await run(assertPublishing, repository, C3);
    assert.equal(rerun.ok, false);
    assert.match(rerun.failures[0], /3{40} is not on master any more/);
    upload(repository);
    assert.equal((await run(finishPublishing, repository, C3, DETAILS)).ok, false);
    assert.equal(publishingCommit(repository.release), C3);
  } finally {
    HISTORY.push(C3);
  }
});

test('an older run cannot start publishing a commit a later run already published', async () => {
  // Run 100's first step failed before it recorded anything. Run 200 then
  // published the same commit, under the next day's version.
  const repository = fakeRepository();
  await publish(repository, C2, 200);
  const published = repository.release.body;

  // "Re-run failed jobs" on run 100 runs that first step again.
  const rerun = await run(beginPublishing, repository, C2, { runId: 100 });
  assert.equal(rerun.ok, false);
  assert.match(rerun.failures[0], /run 200, started later, has published or is publishing 2{40}/);
  assert.equal(repository.release.body, published);
  assert.equal(isComplete(await state(repository), C2), true);

  // A later run may build the same commit again, as a forced rebuild does.
  assert.equal((await run(beginPublishing, repository, C2, { runId: 300 })).ok, true);
});

test('an older run cannot take over a commit a later run is publishing', async () => {
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2, { runId: 200 });
  const rerun = await run(beginPublishing, repository, C2, { runId: 100 });
  assert.equal(rerun.ok, false);
  assert.match(rerun.failures[0], /run 200, started later/);
  assert.equal((await run(assertPublishing, repository, C2, { runId: 200 })).ok, true);
});

test('a re-run for a commit that left master publishes nothing', async () => {
  // Run A was started for X; master's history was then rewritten and run B
  // published C2 from the new history.
  const X = 'f'.repeat(40);
  const repository = fakeRepository();
  await publish(repository, C2, 200);

  // "Re-run all jobs" on A starts publishing X again.
  const restart = await run(beginPublishing, repository, X, { runId: 100 });
  assert.equal(restart.ok, false);
  assert.match(restart.failures[0], /f{40} is not on master any more/);
  assert.equal(repository.tag, C2);
  assert.equal(isComplete(await state(repository), C2), true);
});

test('a commit GitHub no longer has is not on master', async () => {
  const repository = fakeRepository();
  repository.github.rest.repos.compareCommitsWithBasehead = async () => { throw apiError(404); };
  const restart = await run(beginPublishing, repository, C2);
  assert.equal(restart.ok, false);
  assert.match(restart.failures[0], /not on master any more/);
});

test('a re-run of an older run cannot finish over a newer run of the same commit', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // Run 100 pushed its Docker image of C2 and failed before the upload. The
  // next night run 200 built C2 again, under a new dated version, pushed
  // its Docker image and failed in the same place.
  await run(beginPublishing, repository, C2, { runId: 100 });
  await run(beginPublishing, repository, C2, { runId: 200 });

  // "Re-run failed jobs" on run 100 would upload its older Windows build.
  const rerun = await run(assertPublishing, repository, C2, { runId: 100 });
  assert.equal(rerun.ok, false);
  assert.match(rerun.failures[0], /Run 200 is publishing 2{40}/);
  upload(repository);
  const finish = await run(finishPublishing, repository, C2, { ...DETAILS, runId: 100 });
  assert.equal(finish.ok, false);
  assert.equal(isComplete(await state(repository), C2), false);

  // Run 200's own re-run finishes it.
  assert.equal((await run(assertPublishing, repository, C2, { runId: 200 })).ok, true);
  assert.equal((await run(finishPublishing, repository, C2, { ...DETAILS, runId: 200 })).ok, true);
  assert.equal(isComplete(await state(repository), C2), true);
});

test('a rebuild of the same commit that fails part-way is not taken for finished', async () => {
  const repository = fakeRepository();
  await publish(repository, C2);
  assert.equal(isComplete(await state(repository), C2), true);

  // A forced rebuild pushes Docker, then fails before the upload. The tag
  // and the older download are still in place.
  await run(beginPublishing, repository, C2);
  const after = await state(repository);
  assert.deepEqual([after.tag, after.hasDownload, after.publishing], [C2, true, C2]);
  assert.equal(isComplete(after, C2), false);
});

test('finishing refuses a release whose download is missing', async () => {
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2);
  const finish = await run(finishPublishing, repository, C2, DETAILS);
  assert.equal(finish.ok, false);
  assert.match(finish.failures[0], /upload did not finish/);
  assert.equal(publishingCommit(repository.release), C2);
});

test('finishing creates the tag when the release lost it', async () => {
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2);
  upload(repository);
  repository.tag = null;
  assert.equal((await run(finishPublishing, repository, C2, DETAILS)).ok, true);
  assert.equal(repository.tag, C2);
});

test('a failure while finishing leaves the build unfinished', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  await run(beginPublishing, repository, C2);
  upload(repository);
  repository.github.rest.repos.updateRelease = async () => { throw apiError(502); };
  await assert.rejects(run(finishPublishing, repository, C2, DETAILS), /HTTP 502/);
  // The tag moved, but the note is still there, so the build is not complete.
  assert.equal(repository.tag, C2);
  assert.equal(isComplete(await state(repository), C2), false);
});

test('API failures are not mistaken for a missing tag or release', async () => {
  const repository = fakeRepository();
  repository.github.rest.repos.getReleaseByTag = async () => { throw apiError(500); };
  await assert.rejects(state(repository), /HTTP 500/);
  const unlisted = fakeRepository();
  unlisted.github.rest.repos.listReleases = async () => { throw apiError(500); };
  await assert.rejects(state(unlisted), /HTTP 500/);
  const other = fakeRepository();
  other.github.rest.repos.getCommit = async () => { throw apiError(503); };
  await assert.rejects(state(other), /HTTP 503/);
});

test('a draft nightly release left behind is published instead of created again', async () => {
  // A draft is invisible to getReleaseByTag, yet creating another release
  // with its tag fails with 422 already_exists.
  const draft = { id: 9, tag_name: 'nightly', draft: true, prerelease: false, body: '', assets: [ZIP] };
  const repository = fakeRepository({ release: draft });
  const before = await state(repository);
  assert.equal(before.release.id, 9);
  // A draft offers no download, so nothing it holds is complete.
  assert.equal(before.hasDownload, false);

  await publish(repository, C2);
  assert.deepEqual(repository.calls.filter(([kind]) => kind === 'create'), []);
  // The note goes on first, then the tag is created, then the draft is
  // published.
  const [note, tag, published] = repository.calls.slice(0, 3);
  assert.equal(note[0], 'update');
  assert.equal(note[1].draft, undefined);
  assert.match(note[1].body, /nightly-publishing:start 2{40}/);
  assert.deepEqual(tag, ['tag', C2]);
  assert.equal(published[0], 'update');
  assert.deepEqual(
    [published[1].draft, published[1].tag_name, published[1].target_commitish,
      published[1].prerelease, published[1].make_latest],
    [false, 'nightly', 'master', true, 'false'],
  );
  assert.deepEqual([repository.release.id, repository.release.draft], [9, false]);
  assert.equal(repository.tag, C2);
  assert.equal(isComplete(await state(repository), C2), true);
});

test('an older run cannot publish over a newer finished build whose tag is gone', async () => {
  // Run 200 published C3; the release was then turned into a draft and the
  // tag deleted. A re-run of run 100 for C2 must not take it over.
  const repository = fakeRepository();
  await publish(repository, C3, 200);
  repository.release.draft = true;
  repository.tag = null;
  const rerun = await run(beginPublishing, repository, C2, { runId: 100 });
  assert.equal(rerun.ok, false);
  assert.match(rerun.failures[0], /newer nightly build \(3{40}\)/);
  assert.equal(repository.tag, null);
});

test('the newest of several draft nightly releases is the one used', async () => {
  const draft = (id) => ({ id, tag_name: 'nightly', draft: true, body: '', assets: [] });
  const repository = fakeRepository({
    release: draft(12),
    others: [draft(4), { id: 20, tag_name: '3.22.0', draft: false, prerelease: false, assets: [] }],
  });
  assert.equal((await state(repository)).release.id, 12);
});

test('a release that exists although none was found is read again and updated', async () => {
  // A retried create whose first attempt succeeded, or a draft this token
  // can't list: GitHub answers 422 already_exists.
  const repository = fakeRepository();
  const hidden = { id: 7, tag_name: 'nightly', draft: true, body: '', assets: [] };
  const { listReleases } = repository.github.rest.repos;
  let listed = 0;
  repository.github.rest.repos.listReleases = async (params) => {
    listed += 1;
    // Missing from the first listing only.
    if (listed === 1) return { data: [] };
    return listReleases(params);
  };
  repository.release = hidden;
  const begin = await run(beginPublishing, repository, C2);
  assert.deepEqual(begin, { ok: true, failures: [] });
  // The tag the failed create made first is kept; the draft gets its note,
  // then is published.
  assert.deepEqual(repository.calls.map(([kind]) => kind), ['tag', 'create', 'update', 'update']);
  assert.equal(publishingCommit(repository.release), C2);
  assert.equal(repository.release.draft, false);
});

test('a create that keeps failing with 422 is not retried forever', async () => {
  const repository = fakeRepository();
  repository.github.rest.repos.createRelease = async (input) => {
    repository.calls.push(['create', input]);
    throw apiError(422);
  };
  await assert.rejects(run(beginPublishing, repository, C2), /HTTP 422/);
  assert.deepEqual(repository.calls.map(([kind]) => kind), ['tag', 'create', 'create']);
});

// Only publish_release, which can write, sees the draft here; the Docker
// job's check before it would fail instead (see the test above).
test('finishing publishes a release turned back into a draft meanwhile', async () => {
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2);
  upload(repository);
  repository.release.draft = true;
  assert.equal((await run(finishPublishing, repository, C2, DETAILS)).ok, true);
  assert.equal(repository.release.draft, false);
  assert.equal(isComplete(await state(repository), C2), true);
});

test('a run from before a release cannot publish a commit the release contains', async () => {
  // Run 100 recorded C1 and its Docker job failed. Release 3.23.0 was then
  // cut from C2, and the run was re-run.
  const repository = fakeRepository();
  await run(beginPublishing, repository, C1);
  repository.latest = ['3.23.0', C2];
  // The Docker job's check, and the first step of "Re-run all jobs".
  for (const step of [assertPublishing, beginPublishing]) {
    const rerun = await run(step, repository, C1);
    assert.equal(rerun.ok, false);
    assert.match(rerun.failures[0], /release 3\.23\.0 \(2{40}\) already contains 1{40}/);
  }
  assert.equal(publishingCommit(repository.release), C1);

  // The release commit itself, and anything newer, may still be published.
  await publish(repository, C2, 200);
  await publish(repository, C3, 300);
  assert.equal(isComplete(await state(repository), C3), true);
});

test('a release published after the Docker push does not stop the run finishing', async () => {
  // The Docker job checked and pushed C1; release 3.23.0 was cut from C2
  // before the last job ran, or before its failed job was re-run.
  const repository = fakeRepository();
  await publish(repository, C1, 50);
  await run(beginPublishing, repository, C2);
  assert.equal((await run(assertPublishing, repository, C2)).ok, true);
  repository.latest = ['3.23.0', C3];
  assert.equal((await run(assertPublishing, repository, C2, { dockerPushed: true })).ok, true);
  upload(repository);
  assert.equal((await run(finishPublishing, repository, C2, DETAILS)).ok, true);
  assert.equal(isComplete(await state(repository), C2), true);

  // The other checks still apply after the push.
  await run(beginPublishing, repository, C3, { runId: 200 });
  const stale = await run(assertPublishing, repository, C2, { dockerPushed: true });
  assert.equal(stale.ok, false);
  assert.match(stale.failures[0], /Run 200 is publishing 3{40}/);
});

test('the latest release is the highest plain version tag, the one Docker follows', async () => {
  // Releases don't matter: GitHub's latest can be set by hand, and the
  // prerelease box unticked on nightly.
  const repository = fakeRepository({
    tag: C1,
    tagNames: ['3.22.0', '3.23.0', '3.9.0', '3.24.0-rc.1', 'v9.0.0', 'Twitch-Channel-Points-Miner-v2-3.0.0'],
    others: [{ id: 6, tag_name: 'nightly', draft: false, prerelease: false, published_at: '2026-11-25T00:00:00Z' }],
  });
  assert.equal(await latestReleaseTag(repository.github, 'o', 'r'), '3.23.0');
  assert.equal(await latestReleaseTag(fakeRepository({ tag: C1 }).github, 'o', 'r'), null);
  // A published full release counts even when its tag is gone; a draft or
  // a prerelease doesn't.
  const deleted = fakeRepository({
    tagNames: ['3.22.0'],
    others: [
      { id: 7, tag_name: '3.24.0', draft: false, prerelease: false },
      { id: 8, tag_name: '3.25.0', draft: true, prerelease: false },
      { id: 9, tag_name: '3.26.0', draft: false, prerelease: true },
    ],
  });
  assert.equal(await latestReleaseTag(deleted.github, 'o', 'r'), '3.24.0');
  // A plain tag made by hand, with no release, is the latest for Docker,
  // but the highest full release is checked too.
  const handMade = fakeRepository({
    tagNames: ['3.22.0', '99.0.0'],
    others: [{ id: 7, tag_name: '3.22.0', draft: false, prerelease: false }],
  });
  assert.deepEqual(await releaseTags(handMade.github, 'o', 'r'), ['99.0.0', '3.22.0']);
  assert.deepEqual(await releaseTags(deleted.github, 'o', 'r'), ['3.24.0']);
  for (const method of ['listTags', 'listReleases']) {
    const broken = fakeRepository();
    broken.github.rest.repos[method] = async () => { throw apiError(502); };
    await assert.rejects(latestReleaseTag(broken.github, 'o', 'r'), /HTTP 502/);
  }
});

test('every release write names the nightly tag and targets master, not a commit', async () => {
  for (const release of [null, { id: 9, tag_name: 'nightly', draft: true, body: '', assets: [] }]) {
    const repository = fakeRepository({ release });
    await publish(repository, C1);
    await publish(repository, C2);
    const writes = repository.calls.filter(([kind]) => kind === 'create' || kind === 'update');
    // Publishing the draft takes one write more.
    assert.equal(writes.length, release ? 5 : 4);
    for (const [, input] of writes) {
      assert.deepEqual([input.tag_name, input.target_commitish], ['nightly', 'master']);
    }
  }
});

test('the first step creates a missing tag at the commit it publishes, before the release', async () => {
  // Master has moved on since the run started: the tag must not follow it.
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2);
  assert.deepEqual(repository.calls.map(([kind]) => kind), ['tag', 'create']);
  assert.equal(repository.tag, C2);

  // An existing tag is left where it is until the last step.
  const later = fakeRepository({ tag: C1, release: { id: 7, body: '', assets: [ZIP] } });
  await run(beginPublishing, later, C2);
  assert.deepEqual(later.calls.map(([kind]) => kind), ['update']);
  assert.equal(later.tag, C1);
});

test('a missing tag is created only after the release explains it', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // The tag went missing. When the note can't be written, the tag stays
  // missing instead of moving to C2 under C1's notes.
  repository.tag = null;
  const { updateRelease } = repository.github.rest.repos;
  repository.github.rest.repos.updateRelease = async () => { throw apiError(502); };
  await assert.rejects(run(beginPublishing, repository, C2), /HTTP 502/);
  assert.equal(repository.tag, null);
  assert.equal(isComplete(await state(repository), C1), false);

  // When creating the tag fails, the note is there to say so.
  repository.github.rest.repos.updateRelease = updateRelease;
  repository.github.rest.git.createRef = async () => { throw apiError(403); };
  await assert.rejects(run(beginPublishing, repository, C2), /HTTP 403/);
  assert.equal(publishingCommit(repository.release), C2);
  assert.equal(isComplete(await state(repository), C2), false);
});

test('a tag GitHub creates from the release target is moved to the commit being published', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // The tag went missing, and GitHub re-creates it from the target, which
  // is master's head (C3), when the release is updated.
  repository.tag = null;
  const { updateRelease } = repository.github.rest.repos;
  repository.github.rest.repos.updateRelease = async (input) => {
    await updateRelease(input);
    if (!repository.tag) repository.tag = C3;
  };
  assert.equal((await run(beginPublishing, repository, C2)).ok, true);
  assert.equal(repository.tag, C2);
  assert.equal((await run(assertPublishing, repository, C2)).ok, true);
});

test('a re-run moves a tag GitHub created from the target when the first move failed', async () => {
  const repository = fakeRepository();
  await publish(repository, C1);
  // The tag went missing. The note's update makes GitHub create it at
  // master's head (C3), and moving it to C2 fails.
  repository.tag = null;
  const { updateRelease } = repository.github.rest.repos;
  repository.github.rest.repos.updateRelease = async (input) => {
    await updateRelease(input);
    if (!repository.tag) repository.tag = C3;
  };
  const { updateRef } = repository.github.rest.git;
  repository.github.rest.git.updateRef = async () => { throw apiError(502); };
  await assert.rejects(run(beginPublishing, repository, C2), /HTTP 502/);
  assert.deepEqual([repository.tag, publishingCommit(repository.release)], [C3, C2]);

  // C3 was never published: the re-run isn't refused, and moves the tag.
  repository.github.rest.git.updateRef = updateRef;
  assert.equal((await run(beginPublishing, repository, C2)).ok, true);
  assert.equal(repository.tag, C2);
  assert.equal((await run(assertPublishing, repository, C2)).ok, true);

  // Another run's tag stays a newer build.
  const other = fakeRepository();
  await publish(other, C1);
  await run(beginPublishing, other, C2, { runId: 200 });
  other.tag = C3;
  const stale = await run(beginPublishing, other, C2, { runId: 100 });
  assert.equal(stale.ok, false);
  assert.match(stale.failures[0], /newer nightly build \(3{40}\)/);
});

test('a draft whose publishing fails keeps the note and is published by the next attempt', async () => {
  const draft = { id: 9, tag_name: 'nightly', draft: true, body: '', assets: [] };
  const repository = fakeRepository({ release: draft });
  const { updateRelease } = repository.github.rest.repos;
  repository.github.rest.repos.updateRelease = async (input) => {
    if (input.draft === false) throw apiError(502);
    return updateRelease(input);
  };
  await assert.rejects(run(beginPublishing, repository, C2), /HTTP 502/);
  assert.deepEqual([repository.release.draft, repository.tag], [true, C2]);
  assert.equal(publishingCommit(repository.release), C2);

  repository.github.rest.repos.updateRelease = updateRelease;
  assert.equal((await run(beginPublishing, repository, C2)).ok, true);
  assert.equal(repository.release.draft, false);
});

test('a release whose tag is gone fails the publishing steps before they publish', async () => {
  // Listed, then deleted before its commit was read.
  const repository = fakeRepository({ latest: ['3.23.0', null] });
  await assert.rejects(run(beginPublishing, repository, C2), /The tag of release 3\.23\.0 can't be found/);
  assert.equal(repository.release, null);
  // A run that began before the tag went is stopped at the Docker check.
  const begun = fakeRepository();
  await run(beginPublishing, begun, C2);
  begun.latest = ['3.23.0', null];
  await assert.rejects(run(assertPublishing, begun, C2), /The tag of release 3\.23\.0 can't be found/);
  // After the Docker push, the release check no longer applies.
  assert.equal((await run(assertPublishing, begun, C2, { dockerPushed: true })).ok, true);
});

test('a tag created by someone else in the meantime is not an error', async () => {
  const repository = fakeRepository();
  const { createRef } = repository.github.rest.git;
  repository.github.rest.git.createRef = async (input) => {
    repository.tag = C1;
    return createRef(input);
  };
  assert.deepEqual(await run(beginPublishing, repository, C2), { ok: true, failures: [] });
  assert.equal(repository.tag, C1);
  assert.equal(publishingCommit(repository.release), C2);
  for (const status of [403, 422]) {
    // A 422 that leaves no tag is a rejected request, not a tag created first.
    const broken = fakeRepository();
    broken.github.rest.git.createRef = async () => { throw apiError(status); };
    await assert.rejects(run(beginPublishing, broken, C2), new RegExp(`HTTP ${status}`));
    assert.equal(broken.release, null);
  }
});

test('a release turned back into a draft says how to publish again', async () => {
  const repository = fakeRepository();
  await run(beginPublishing, repository, C2);
  // What a job that can only read sees: neither the draft nor drafts listed.
  repository.release.draft = true;
  repository.github.rest.repos.listReleases = async () => ({ data: [] });
  const check = await run(assertPublishing, repository, C2);
  assert.equal(check.ok, false);
  assert.match(check.failures[0], /deleted or turned back into a draft\. Re-run all jobs/);
});

test('release notes link the commit, the changes and the downloads', () => {
  const notes = releaseNotes({ repoUrl: 'https://github.com/o/r', sha: C2, run: 100, ...DETAILS });
  assert.ok(notes.trimEnd().endsWith(`<!-- nightly-published: ${C2} 100 -->`));
  assert.match(notes, /Version: `3\.22\.0\+nightly\.20261119\.2222222`/);
  assert.match(notes, /\[`2222222`\]\(https:\/\/github\.com\/o\/r\/commit\/2{40}\)/);
  assert.match(notes, /Built: 2026-11-19 \(UTC\)/);
  assert.match(notes, /compare\/3\.22\.0\.\.\.2{40}/);
  assert.match(notes, /docker pull ns\/miner:nightly/);
  assert.ok(notes.includes(NIGHTLY_ASSET));
  // Before the first release there is nothing to compare with.
  const first = releaseNotes({ repoUrl: 'https://github.com/o/r', sha: C2, ...DETAILS, releaseTag: '' });
  assert.doesNotMatch(first, /compare/);
});
