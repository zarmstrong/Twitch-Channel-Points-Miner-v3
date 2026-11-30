'use strict';

// Publishing a nightly build takes several steps in several jobs: the Docker
// push, the Windows upload, the release notes and the `nightly` tag. Any of
// them can fail, and a failed run can be re-run nights later. The nightly
// release records which run is publishing which commit, in a block at the
// top of its notes that is written before anything is pushed and removed by
// the last step. That block is what keeps runs from publishing over each
// other, and what tells a later run that the last one didn't finish. It
// names the run as well as the commit, because two runs can build the same
// commit into different builds: the version carries the build date.

const { compareStableTags, isStableTag, newestStableTag } = require('./docker-latest-tag');

const NIGHTLY_TAG = 'nightly';
// Nightly builds are builds of this branch.
const PUBLISH_BRANCH = 'master';
// The file nightly.yml uploads to the nightly release.
const NIGHTLY_ASSET = 'TwitchChannelPointsMiner-Portable-nightly.zip';
const PUBLISHING_BLOCK =
  /<!-- nightly-publishing:start ([0-9a-f]{40}) (\d+) -->[\s\S]*?<!-- nightly-publishing:end -->\n*/;

// The last line of finished release notes: the commit and the run they describe.
const PUBLISHED_MARK = /<!-- nightly-published: ([0-9a-f]{40}) (\d+) -->/;

// The commit a tag points to, or null when the tag doesn't exist.
async function tagCommit(github, owner, repo, tag) {
  try {
    const { data } = await github.rest.repos.getCommit({ owner, repo, ref: `tags/${tag}` });
    return data.sha;
  } catch (error) {
    // 422 is how the API answers for a ref that doesn't resolve to a commit.
    if (error.status === 404 || error.status === 422) return null;
    throw error;
  }
}

// True when `sha` is part of the history of `head`. Histories that have
// diverged, or a commit GitHub no longer has, are not.
async function contains(github, owner, repo, head, sha) {
  try {
    const { data } = await github.rest.repos.compareCommitsWithBasehead({
      owner, repo, basehead: `${sha}...${head}`, per_page: 1, page: 1,
    });
    return data.status === 'ahead' || data.status === 'identical';
  } catch (error) {
    if (error.status === 404) return false;
    throw error;
  }
}

// True when the build at `other` already contains `sha` and more.
async function isOlderThan(github, owner, repo, sha, other) {
  return Boolean(other) && other !== sha && (await contains(github, owner, repo, other, sha));
}

// The release tags a nightly build must not be older than, latest first,
// or none before the first release. The first is the latest release: the
// highest plain MAJOR.MINOR.PATCH among the tags, which is what Docker's
// `latest` follows (docker-latest-tag.js), and the published full
// releases, so a release whose tag was deleted is still found and its
// missing tag then stops publishing. The others are the highest published
// full release and every plain tag at or above it: Docker's `latest` can
// be on any of them (a version published to Docker without a GitHub
// release), and a plain tag made by hand on an old commit could otherwise
// hide them. Not GitHub's latest release, which can be set by hand: on an
// older release published again, or on `nightly` after its prerelease box
// was unticked.
async function releaseTags(github, owner, repo) {
  const tags = await github.paginate(
    github.rest.repos.listTags,
    { owner, repo, per_page: 100 },
    (response) => response.data.map((entry) => entry.name),
  );
  const releases = await github.paginate(github.rest.repos.listReleases, {
    owner, repo, per_page: 100,
  });
  const published = releases
    .filter((release) => !release.draft && !release.prerelease)
    .map((release) => release.tag_name);
  const full = newestStableTag(published);
  const above = tags
    .filter((tag) => isStableTag(tag) && (!full || compareStableTags(tag, full) >= 0))
    .sort((left, right) => compareStableTags(right, left));
  const candidates = [newestStableTag([...tags, ...published]), full, ...above];
  return [...new Set(candidates.filter(Boolean))];
}

// The tag of the latest release (see releaseTags), or null before the first.
async function latestReleaseTag(github, owner, repo) {
  return (await releaseTags(github, owner, repo))[0] || null;
}

// The nightly release, or null when there is none. Normally it is the
// published release with the nightly tag. getReleaseByTag never returns a
// draft, so a draft one (left over, or turned back into a draft by hand) is
// looked for among all releases: creating another release with the tag
// would fail with 422 already_exists. Drafts are only listed for a token
// that can write the repository's contents, so a read-only job sees none.
async function nightlyRelease(github, owner, repo) {
  try {
    const { data } = await github.rest.repos.getReleaseByTag({ owner, repo, tag: NIGHTLY_TAG });
    return data;
  } catch (error) {
    if (error.status !== 404) throw error;
  }
  const releases = await github.paginate(github.rest.repos.listReleases, {
    owner, repo, per_page: 100,
  });
  const drafts = releases.filter((release) => release.draft && release.tag_name === NIGHTLY_TAG);
  // The newest, when there are several.
  return drafts.sort((left, right) => right.id - left.id)[0] || null;
}

// The build a run has started publishing and not finished, as its commit
// and the id of the workflow run, or null. A re-run keeps its run's id.
function publishingBuild(release) {
  const match = PUBLISHING_BLOCK.exec(release?.body || '');
  return match ? { sha: match[1], run: match[2] } : null;
}

// The build the finished nightly release was made from, as its commit and
// the id of the workflow run that published it, or null.
function publishedBuild(release) {
  const match = PUBLISHED_MARK.exec(release?.body || '');
  return match ? { sha: match[1], run: match[2] } : null;
}

// The commit a run has started publishing and not finished, or null.
function publishingCommit(release) {
  return publishingBuild(release)?.sha || null;
}

// True when the release records this run as the one publishing `sha`.
function isPublishing(release, sha, run) {
  const build = publishingBuild(release);
  return Boolean(build) && build.sha === sha && build.run === String(run);
}

// Where nightly publishing stands: the commit the tag is on, the commit a
// run started publishing and didn't finish, the builds the release names
// (published and being published), and whether the download exists. A
// draft release offers no download, so its build is never complete.
async function nightlyState(github, owner, repo) {
  const release = await nightlyRelease(github, owner, repo);
  return {
    release,
    tag: await tagCommit(github, owner, repo, NIGHTLY_TAG),
    publishing: publishingCommit(release),
    published: publishedBuild(release)?.sha || null,
    builds: [publishedBuild(release), publishingBuild(release)].filter(Boolean),
    hasDownload: Boolean(release) && !release.draft && (release.assets || []).some(
      (asset) => asset.name === NIGHTLY_ASSET && asset.state === 'uploaded',
    ),
  };
}

// True when the nightly build of `sha` was published completely: the tag
// is on it, the notes the last step writes name it, and nothing is being
// published. The tag alone isn't enough: the first step can create a
// missing one before it records anything.
function isComplete(state, sha) {
  return Boolean(sha) && state.tag === sha && state.published === sha && state.hasDownload
    && !state.publishing;
}

// True when the tag is on a commit no finished build is from, while the
// release records this run as publishing `sha`: GitHub created it from the
// release's target when this run's first step wrote its note, and moving
// it to `sha` failed. It is no newer build, and the first step moves it.
function isStrayTag(state, sha, run) {
  return Boolean(state.tag) && state.tag !== sha && state.tag !== state.published
    && isPublishing(state.release, sha, run);
}

// Why run `run` must not publish `sha` now, or null when it may. A run can
// be re-run long after it was started, in whole or only its failed jobs,
// and it keeps the commit and the build it was started with.
// `releaseTags` are the tags from releaseTags.
async function outOfDateReason(github, owner, repo, state, sha, run, releaseTags = []) {
  // After history was rewritten, "newer" can't be told from the commits.
  if (!(await contains(github, owner, repo, PUBLISH_BRANCH, sha))) {
    return `${sha} is not on ${PUBLISH_BRANCH} any more`;
  }
  // The finished nightly build (where the tag is, and what the notes name:
  // the tag can be missing), or one another run has started publishing.
  const tag = isStrayTag(state, sha, run) ? null : state.tag;
  for (const other of new Set([tag, state.published, state.publishing].filter(Boolean))) {
    if (await isOlderThan(github, owner, repo, sha, other)) {
      return `a newer nightly build (${other}) is published or being published`;
    }
  }
  // Two runs can build the same commit, into builds with different dates.
  // Run ids only grow, so the later run's build is the newer one.
  for (const build of state.builds) {
    if (build.sha === sha && BigInt(build.run) > BigInt(run)) {
      return `run ${build.run}, started later, has published or is publishing ${sha}`;
    }
  }
  // A run from before a release must not put nightly behind it. The release
  // commit itself may be published: nothing newer exists then. Releases are
  // published by another workflow, outside this one's concurrency group,
  // so one published after the Docker job checked this isn't caught: the
  // run finishes, and nightly stays on that build until something is merged
  // after the release, as when a release follows a nightly build.
  for (const releaseTag of releaseTags) {
    const released = await tagCommit(github, owner, repo, releaseTag);
    // Without the commit there is nothing to tell an older build by. This
    // needs someone to restore the tag, so it fails the run instead of
    // skipping it: a skipped scheduled run looks green while nightly
    // stops updating.
    if (!released) {
      throw new Error(
        `The tag of release ${releaseTag} can't be found, so no nightly build can be checked `
        + 'against it. Restore the tag (or delete the release) before nightly builds can publish.',
      );
    }
    if (await isOlderThan(github, owner, repo, sha, released)) {
      return `release ${releaseTag} (${released}) already contains ${sha}`;
    }
  }
  return null;
}

// outOfDateReason, checked against the latest release as it is now.
async function currentOutOfDateReason(github, owner, repo, state, sha, run) {
  const tags = await releaseTags(github, owner, repo);
  return outOfDateReason(github, owner, repo, state, sha, run, tags);
}

// Every release write names the tag and sets the release's target to the
// branch. GitHub refuses (404) to create or update a release whose target
// commit changes a workflow file compared with the default branch, unless
// the token may change workflows, which a workflow's GITHUB_TOKEN never
// may. A commit's target would start failing every write as soon as a
// workflow changed on master after it; the branch itself never differs.
const RELEASE_TARGET = { tag_name: NIGHTLY_TAG, target_commitish: PUBLISH_BRANCH };

// Creates the nightly tag at `sha`. When it exists by then, another run
// creating it first is fine (the checks that follow read where it is),
// unless `move` is set: this run has recorded itself in the release, and
// the tag can only have come from GitHub creating it from the release's
// target, master, so it is moved to `sha`.
async function createTag(github, owner, repo, sha, { move = false } = {}) {
  try {
    await github.rest.git.createRef({ owner, repo, ref: `refs/tags/${NIGHTLY_TAG}`, sha });
  } catch (error) {
    // 422 is also how the API answers a request it rejects for another
    // reason, so the tag must really be there now.
    if (error.status !== 422) throw error;
    const current = await tagCommit(github, owner, repo, NIGHTLY_TAG);
    if (!current) throw error;
    if (move && current !== sha) {
      await github.rest.git.updateRef({ owner, repo, ref: `tags/${NIGHTLY_TAG}`, sha, force: true });
    }
  }
}

function publishingBlock(sha, run) {
  return [
    `<!-- nightly-publishing:start ${sha} ${run} -->`,
    `> **A new nightly build (\`${sha.slice(0, 7)}\`) is being published.** Until this note goes away, the download below and the Docker image may come from different builds. If it is still here hours later, that run failed and the next nightly run publishes again.`,
    '<!-- nightly-publishing:end -->',
    '',
    '',
  ].join('\n');
}

// First publishing step: records this run and `sha` in the release before
// anything is pushed, creating the release on the first night, or
// publishing it when it is a draft. Fails when the commit is out of date,
// which a re-run of an earlier run can be.
async function beginPublishing({ github, context, core, sha }) {
  const { owner, repo } = context.repo;
  // A second pass only follows a create that found the release existing.
  for (let pass = 1; ; pass += 1) {
    const state = await nightlyState(github, owner, repo);
    const outOfDate = await currentOutOfDateReason(github, owner, repo, state, sha, context.runId);
    if (outOfDate) {
      core.setFailed(`This run is out of date and publishes nothing: ${outOfDate}.`);
      return false;
    }
    const previous = (state.release?.body || '').replace(PUBLISHING_BLOCK, '');
    const body = publishingBlock(sha, context.runId) + previous;
    // The release's target is only used to create a missing tag, so the
    // tag is created here instead, at `sha`. An existing release gets its
    // note first: a tag moved to `sha` under the previous build's notes
    // would otherwise go unexplained if a later write failed. A draft is
    // published last, once the tag is there.
    if (state.release) {
      // tag_name goes with every update: GitHub can drop a draft's tag
      // when an update leaves it out.
      const update = {
        owner, repo, release_id: state.release.id, ...RELEASE_TARGET,
        prerelease: true, make_latest: 'false',
      };
      await github.rest.repos.updateRelease({ ...update, body });
      // GitHub may create a missing tag from the target with this update.
      if (!state.tag || isStrayTag(state, sha, context.runId)) {
        await createTag(github, owner, repo, sha, { move: true });
      }
      if (state.release.draft) await github.rest.repos.updateRelease({ ...update, draft: false });
      break;
    }
    if (!state.tag) await createTag(github, owner, repo, sha);
    try {
      // Created without its file, so it is never a draft. A prerelease is
      // never the latest release, which is what the miner's update check reads.
      await github.rest.repos.createRelease({
        owner, repo, ...RELEASE_TARGET, name: 'Nightly build',
        body, prerelease: true, draft: false, make_latest: 'false',
      });
      break;
    } catch (error) {
      // 422 already_exists: a release with the tag that wasn't found above,
      // such as one a retried request had already created. Read it again
      // and update it instead.
      if (error.status !== 422 || pass > 1) throw error;
      core.info('A nightly release already exists; reading it again.');
    }
  }
  core.info(`Publishing ${sha} as the nightly build.`);
  return true;
}

// Run by each publishing job right before it publishes. The plan's answer
// and beginPublishing can both be stale by then: "Re-run failed jobs" on an
// earlier run re-runs neither. Only the run recorded in the release may go on.
// `dockerPushed` is set by the jobs after the Docker push. A release that
// contains the commit no longer stops them: the image is out already, and
// stopping would leave the download and the image on different builds.
async function assertPublishing({ github, context, core, sha, dockerPushed = false }) {
  const { owner, repo } = context.repo;
  const state = await nightlyState(github, owner, repo);
  if (!isPublishing(state.release, sha, context.runId)) {
    const build = publishingBuild(state.release);
    let message;
    if (build) {
      message = `Run ${build.run} is publishing ${build.sha} as the nightly build; this run is out of date.`;
    } else if (!state.release) {
      // A job that can only read can't see a draft release.
      message = 'There is no published nightly release: it was deleted or turned back into a draft. '
        + 'Re-run all jobs, or wait for the next nightly run, to publish again.';
    } else {
      message = `The nightly release doesn't record this run as publishing ${sha}; it is out of date.`;
    }
    core.setFailed(message);
    return false;
  }
  // The commit can have gone out of date since this run recorded it, or a
  // release can have shipped it since.
  const outOfDate = dockerPushed
    ? await outOfDateReason(github, owner, repo, state, sha, context.runId, [])
    : await currentOutOfDateReason(github, owner, repo, state, sha, context.runId);
  if (outOfDate) {
    core.setFailed(`This run is out of date and publishes nothing: ${outOfDate}.`);
    return false;
  }
  return true;
}

function releaseNotes({ repoUrl, sha, run, version, date, releaseTag, image }) {
  const built = `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`;
  const lines = [
    `An automatic build of the newest code on \`master\`. It passed the automated tests, but nobody has tried it against Twitch. Expect bugs, and use the [latest release](${repoUrl}/releases/latest) unless you want to test a fix early.`,
    '',
    `* Version: \`${version}\``,
    `* Commit: [\`${sha.slice(0, 7)}\`](${repoUrl}/commit/${sha})`,
    `* Built: ${built} (UTC)`,
  ];
  if (releaseTag) {
    lines.push(`* [Changes since ${releaseTag}](${repoUrl}/compare/${releaseTag}...${sha})`);
  }
  lines.push(
    '',
    '### Windows',
    '',
    `Download \`${NIGHTLY_ASSET}\` below. Only the portable build is published nightly.`,
    '',
    '### Docker image',
    '',
    '```bash',
    `docker pull ${image}:nightly`,
    '```',
    '',
    `<!-- nightly-published: ${sha} ${run} -->`,
    '',
  );
  return lines.join('\n');
}

// Last publishing step, after the Docker push and the Windows upload: moves
// the tag, then replaces the notes, which removes the publishing block. A
// failure before that leaves the block in place, so the next run publishes
// again instead of taking the build for finished.
async function finishPublishing({
  github, context, core, sha, version, date, releaseTag, image,
}) {
  const { owner, repo } = context.repo;
  if (!(await assertPublishing({ github, context, core, sha, dockerPushed: true }))) return false;
  const release = await nightlyRelease(github, owner, repo);
  if (!(release.assets || []).some((asset) => asset.name === NIGHTLY_ASSET && asset.state === 'uploaded')) {
    core.setFailed(`The nightly release has no ${NIGHTLY_ASSET}; the upload did not finish.`);
    return false;
  }
  try {
    await github.rest.git.updateRef({ owner, repo, ref: `tags/${NIGHTLY_TAG}`, sha, force: true });
  } catch (error) {
    // 422 is how the API answers for a tag that doesn't exist.
    if (error.status !== 404 && error.status !== 422) throw error;
    await github.rest.git.createRef({ owner, repo, ref: `refs/tags/${NIGHTLY_TAG}`, sha });
  }
  const repoUrl = `${context.serverUrl}/${owner}/${repo}`;
  await github.rest.repos.updateRelease({
    owner,
    repo,
    release_id: release.id,
    ...RELEASE_TARGET,
    name: `Nightly build ${version}`,
    body: releaseNotes({ repoUrl, sha, run: context.runId, version, date, releaseTag, image }),
    // Published again if it was turned back into a draft since it began.
    draft: false,
    prerelease: true,
    make_latest: 'false',
  });
  core.info(`Published ${version} (${sha}) as the nightly build.`);
  return true;
}

module.exports = {
  NIGHTLY_ASSET,
  assertPublishing,
  beginPublishing,
  finishPublishing,
  isComplete,
  latestReleaseTag,
  outOfDateReason,
  releaseTags,
  nightlyState,
  publishingCommit,
  releaseNotes,
  tagCommit,
};
