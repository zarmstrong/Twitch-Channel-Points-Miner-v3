'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const {
  closeReleasedIssues,
  commitsBetween,
  isReleasePleasePullRequest,
  markIssuesAwaitingRelease,
  previousPublishedRelease,
  releasePullRequests,
  shouldCloseIssue,
  uniqueOpenIssues,
} = require('./release-linked-issues');

test('ordinary PRs are distinct from Release Please PRs', () => {
  assert.equal(isReleasePleasePullRequest(['bug']), false);
  assert.equal(isReleasePleasePullRequest(['autorelease: pending']), true);
  assert.equal(isReleasePleasePullRequest(['autorelease: tagged']), true);
});

test('issue selection is open-only and deduplicated', () => {
  const issues = uniqueOpenIssues([
    { number: 1, state: 'OPEN' },
    { number: 1, state: 'OPEN' },
    { number: 2, state: 'CLOSED' },
  ]);
  assert.deepEqual(issues.map((issue) => issue.number), [1]);
  assert.equal(shouldCloseIssue({
    state: 'OPEN', labels: { nodes: [{ name: 'awaiting-release' }] },
  }), true);
  assert.equal(shouldCloseIssue({
    state: 'CLOSED', labels: { nodes: [{ name: 'awaiting-release' }] },
  }), false);
  assert.equal(shouldCloseIssue({ state: 'OPEN', labels: { nodes: [] } }), false);
});

const BOT = { login: 'github-actions[bot]', type: 'Bot' };
// Releases 1 and 2; the current cycle starts when 2 was tagged.
const RELEASES = [
  { tag_name: '2.0.0', draft: false, published_at: '2026-02-01T00:00:00Z' },
  { tag_name: '1.0.0', draft: false, published_at: '2026-01-01T00:00:00Z' },
];
// Each tag is committed a day before its release is published.
const TAG_DATES = {
  '1.0.0': '2025-12-31T00:00:00Z',
  '2.0.0': '2026-01-31T00:00:00Z',
  '3.0.0': '2026-02-28T00:00:00Z',
};

async function getTagCommit({ ref }) {
  if (!TAG_DATES[ref]) throw new Error(`Unexpected commit ${ref}`);
  return { data: { commit: { committer: { date: TAG_DATES[ref] } } } };
}

// Merge commits by PR number. #9 is the fix being marked or released; #5 is
// an earlier fix that release 2 shipped.
const PULL_SHAS = { 5: 'old', 9: 'abc' };
const SHIPPED = ['old'];

async function getPull({ pull_number: number }) {
  if (!PULL_SHAS[number]) throw new Error(`Unexpected PR ${number}`);
  return { data: { number, merged_at: '2026-01-15T00:00:00Z', merge_commit_sha: PULL_SHAS[number] } };
}

function marker(createdAt = '2026-02-10T00:00:00Z', user = BOT, pull = 9) {
  return {
    body: `<!-- awaiting-release -->\nThe fix in #${pull} was merged and is awaiting release.`,
    user,
    created_at: createdAt,
  };
}

// Answers `sha...tag`, which asks whether a release contains a commit.
function containment(basehead, tags, released) {
  const [base, head] = basehead.split('...');
  if (!tags.has(head) || tags.has(base)) return null;
  return { data: { status: released.includes(base) ? 'ahead' : 'behind' } };
}

function markingGithub({
  pulls, mutations, comments = [], compare, releases = RELEASES, issueState = 'open',
  released = SHIPPED,
}) {
  const tags = new Set(releases.map((release) => release.tag_name));
  const listPullRequestsAssociatedWithCommit = () => {};
  const listComments = () => {};
  const listReleases = () => {};
  return {
    graphql: async () => ({ repository: { pullRequest: {
      closingIssuesReferences: {
        nodes: [{
          repository: { nameWithOwner: 'o/r' },
          number: 1,
          state: 'OPEN',
          labels: { nodes: [{ name: 'awaiting-release' }] },
        }],
        pageInfo: { hasNextPage: false },
      },
    } } }),
    paginate: async (method, ...args) => {
      if (method === listPullRequestsAssociatedWithCommit) {
        return typeof pulls === 'function' ? pulls(args[0].commit_sha) : pulls;
      }
      if (method === listComments) return comments;
      if (method === listReleases) return releases;
      throw new Error('Unexpected paginated method');
    },
    rest: {
      repos: {
        listReleases,
        listPullRequestsAssociatedWithCommit,
        getCommit: getTagCommit,
        compareCommitsWithBasehead: async (input) => {
          const contained = containment(input.basehead, tags, released);
          if (contained) return contained;
          if (!compare) throw new Error('Unexpected compare');
          return compare(input);
        },
      },
      pulls: { get: getPull },
      issues: {
        listComments,
        get: async () => ({ data: { state: issueState } }),
        addLabels: async (input) => mutations.push(['label', input]),
        createComment: async (input) => mutations.push(['comment', input]),
      },
    },
  };
}

test('marking is idempotent when label and comment already exist', async () => {
  const mutations = [];
  await markIssuesAwaitingRelease({
    github: markingGithub({
      pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
      mutations,
      comments: [marker()],
    }),
    context: {
      repo: { owner: 'o', repo: 'r' },
      payload: { after: 'abc', commits: [{ id: 'abc' }] },
    },
    core: { info() {} },
  });
  assert.deepEqual(mutations, []);
});

test('marking finds the merged PR from the pushed merge commit', async () => {
  const mutations = [];
  await markIssuesAwaitingRelease({
    github: markingGithub({
      pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
      mutations,
    }),
    context: {
      repo: { owner: 'o', repo: 'r' },
      payload: { after: 'abc', commits: [{ id: 'abc' }] },
    },
    core: { info() {} },
  });
  assert.equal(mutations.length, 1);
  assert.equal(mutations[0][0], 'comment');
  assert.match(mutations[0][1].body, /The fix in #9 was merged/);
  // A retried comment could be posted twice; a re-run skips it instead.
  assert.deepEqual(mutations[0][1].request, { retries: 0 });
});

test('marking never retries its writes', async () => {
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
  });
  // Unlabelled, so marking both labels and comments.
  github.graphql = issueGraphql({ number: 1, state: 'OPEN', labels: { nodes: [] } });
  await markIssuesAwaitingRelease({
    github,
    context: {
      repo: { owner: 'o', repo: 'r' },
      payload: { after: 'abc', commits: [{ id: 'abc' }] },
    },
    core: { info() {} },
  });
  assert.deepEqual(mutations.map(([kind]) => kind), ['label', 'comment']);
  for (const [kind, input] of mutations) {
    assert.deepEqual(input.request, { retries: 0 }, kind);
  }
});

test('marking includes the pushed head when the commit list is truncated', async () => {
  const mutations = [];
  await markIssuesAwaitingRelease({
    github: markingGithub({
      pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
      mutations,
    }),
    context: {
      repo: { owner: 'o', repo: 'r' },
      payload: { after: 'abc', commits: [{ id: 'older' }] },
    },
    core: { info() {} },
  });
  assert.equal(mutations.length, 1);
  assert.match(mutations[0][1].body, /The fix in #9 was merged/);
});

test('marking skips direct pushes and Release Please merges', async () => {
  for (const pulls of [
    [],
    [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'other', labels: [] }],
    [{
      number: 9,
      merged_at: '2026-01-01',
      merge_commit_sha: 'abc',
      labels: [{ name: 'autorelease: pending' }],
    }],
  ]) {
    const mutations = [];
    const info = [];
    await markIssuesAwaitingRelease({
      github: markingGithub({ pulls, mutations }),
      context: {
        repo: { owner: 'o', repo: 'r' },
        payload: { after: 'abc', commits: [{ id: 'abc' }] },
      },
      core: { info: (message) => info.push(message) },
    });
    assert.deepEqual(mutations, []);
    assert.match(info.at(-1), /No merged ordinary PR/);
  }
});

test('release PR selection requires a range commit to be the merge commit', () => {
  const pulls = releasePullRequests(['a', 'b'], {
    a: [
      { number: 10, merged_at: '2026-01-01', merge_commit_sha: 'a' },
      { number: 11, merged_at: null, merge_commit_sha: 'a' },
      {
        number: 13,
        merged_at: '2026-01-01',
        merge_commit_sha: 'a',
        labels: [{ name: 'autorelease: tagged' }],
      },
    ],
    b: [{ number: 10, merged_at: '2026-01-01', merge_commit_sha: 'a' }],
    c: [{ number: 12, merged_at: '2026-01-01', merge_commit_sha: 'c' }],
  });
  assert.deepEqual(pulls.map((pull) => pull.number), [10]);
});

test('tag comparison collects every page', async () => {
  const calls = [];
  const github = {
    rest: { repos: { compareCommitsWithBasehead: async ({ page }) => {
      calls.push(page);
      return { data: {
        status: 'ahead', total_commits: 3,
        commits: page === 1 ? [{ sha: 'a' }, { sha: 'b' }] : [{ sha: 'c' }],
      } };
    } } },
  };
  assert.deepEqual(await commitsBetween(github, 'o', 'r', '1.0.0', '2.0.0'), ['a', 'b', 'c']);
  assert.deepEqual(calls, [1, 2]);
});

test('tag comparison fails safely when results are truncated', async () => {
  const github = {
    rest: { repos: { compareCommitsWithBasehead: async ({ page }) => ({ data: {
      status: 'ahead', total_commits: 2, commits: page === 1 ? [{ sha: 'a' }] : [],
    } }) } },
  };
  await assert.rejects(
    commitsBetween(github, 'o', 'r', '1.0.0', '2.0.0'),
    /refusing partial processing/,
  );
});

test('previous release selection uses publication time and fails safely', async () => {
  const releases = [
    { tag_name: '2.0.0', draft: false, published_at: '2026-03-03T00:00:00Z' },
    { tag_name: 'old', draft: false, published_at: '2026-01-01T00:00:00Z' },
    { tag_name: '1.0.0', draft: false, published_at: '2026-02-02T00:00:00Z' },
    { tag_name: 'draft', draft: true, published_at: '2026-02-03T00:00:00Z' },
  ];
  const github = {
    paginate: async () => releases,
    rest: { repos: { listReleases() {} } },
  };
  assert.equal((await previousPublishedRelease(github, 'o', 'r', '2.0.0')).tag_name, '1.0.0');
  assert.equal(await previousPublishedRelease(github, 'o', 'r', 'missing'), null);
});

test('previous release selection skips prereleases', async () => {
  const releases = [
    { tag_name: '3.0.0-rc.1', draft: false, prerelease: true, published_at: '2026-03-04T00:00:00Z' },
    { tag_name: '2.0.0', draft: false, published_at: '2026-03-03T00:00:00Z' },
    // The rolling nightly build, published between releases 1 and 2.
    { tag_name: 'nightly', draft: false, prerelease: true, published_at: '2026-03-01T00:00:00Z' },
    { tag_name: '1.0.0', draft: false, published_at: '2026-02-02T00:00:00Z' },
  ];
  const github = {
    paginate: async () => releases,
    rest: { repos: { listReleases() {} } },
  };
  assert.equal((await previousPublishedRelease(github, 'o', 'r', '2.0.0')).tag_name, '1.0.0');
  assert.equal((await previousPublishedRelease(github, 'o', 'r', '3.0.0-rc.1')).tag_name, '2.0.0');
});

test('release orchestration comments, closes, and tolerates an already removed label', async () => {
  const calls = [];
  const listReleases = () => {};
  const listPullRequestsAssociatedWithCommit = () => {};
  const listComments = () => {};
  const github = {
    graphql: async () => ({ repository: { pullRequest: {
      closingIssuesReferences: {
        nodes: [{
          repository: { nameWithOwner: 'o/r' },
          number: 42,
          state: 'OPEN',
          labels: { nodes: [{ name: 'awaiting-release' }] },
        }],
        pageInfo: { hasNextPage: false },
      },
    } } }),
    paginate: async (method) => {
      if (method === listReleases) {
        return [
          { tag_name: '2.0.0', draft: false, published_at: '2026-02-01T00:00:00Z' },
          { tag_name: '1.0.0', draft: false, published_at: '2026-01-01T00:00:00Z' },
        ];
      }
      if (method === listPullRequestsAssociatedWithCommit) {
        return [{
          number: 9,
          merged_at: '2026-01-15T00:00:00Z',
          merge_commit_sha: 'abc',
          labels: [],
        }];
      }
      if (method === listComments) return [];
      throw new Error('Unexpected paginated method');
    },
    rest: {
      repos: {
        listReleases,
        listPullRequestsAssociatedWithCommit,
        getCommit: getTagCommit,
        compareCommitsWithBasehead: async () => ({ data: {
          status: 'ahead', total_commits: 1, commits: [{ sha: 'abc' }],
        } }),
      },
      issues: {
        listComments,
        createComment: async (input) => calls.push(['comment', input]),
        update: async (input) => calls.push(['update', input]),
        removeLabel: async (input) => {
          calls.push(['remove', input]);
          const error = new Error('Label does not exist');
          error.status = 404;
          throw error;
        },
      },
    },
  };
  const info = [];
  await closeReleasedIssues({
    github,
    context: { repo: { owner: 'o', repo: 'r' } },
    core: { info: (message) => info.push(message) },
    tag: '2.0.0',
  });

  assert.equal(calls[0][0], 'comment');
  assert.equal(calls[0][1].body, 'Released in 2.0.0.');
  // A retry resends a write without the checks before it, so none are retried.
  for (const [kind, input] of calls) {
    assert.deepEqual(input.request, { retries: 0 }, kind);
  }
  assert.deepEqual(
    { state: calls[1][1].state, reason: calls[1][1].state_reason },
    { state: 'closed', reason: 'completed' },
  );
  assert.equal(calls[2][0], 'remove');
  assert.match(info.at(-1), /no longer has awaiting-release/);
});

function pullFor(sha) {
  const numbers = { m1: 11, m2: 12 };
  return numbers[sha]
    ? [{ number: numbers[sha], merged_at: '2026-01-01', merge_commit_sha: sha, labels: [] }]
    : [];
}

test('marking recovers merges the push payload left out', async () => {
  const mutations = [];
  const compared = [];
  await markIssuesAwaitingRelease({
    github: markingGithub({
      pulls: pullFor,
      mutations,
      compare: async (input) => {
        compared.push(input.basehead);
        return { data: { status: 'ahead', total_commits: 3, commits: [
          { sha: 'm1' }, { sha: 'm2' }, { sha: 'direct' },
        ] } };
      },
    }),
    context: {
      repo: { owner: 'o', repo: 'r' },
      // The truncated payload lists only the last commit, a direct one.
      payload: { before: 'b0', after: 'direct', commits: [{ id: 'direct' }] },
    },
    core: { info() {} },
  });
  assert.deepEqual(compared, ['b0...direct']);
  const commented = mutations.filter(([kind]) => kind === 'comment').map(([, input]) => input.body);
  assert.equal(commented.length, 2);
  assert.match(commented[0], /The fix in #11 was merged/);
  assert.match(commented[1], /The fix in #12 was merged/);
});

test('marking falls back to the payload when a force push diverges', async () => {
  const mutations = [];
  await markIssuesAwaitingRelease({
    github: markingGithub({
      pulls: pullFor,
      mutations,
      compare: async () => ({ data: { status: 'diverged', total_commits: 0, commits: [] } }),
    }),
    context: {
      repo: { owner: 'o', repo: 'r' },
      payload: { before: 'b0', after: 'm1', commits: [{ id: 'm1' }] },
    },
    core: { info() {} },
  });
  assert.equal(mutations.filter(([kind]) => kind === 'comment').length, 1);
});

test('marking skips the compare for a new branch or deleted head', async () => {
  for (const payload of [
    { before: '0000000000000000000000000000000000000000', after: 'm1', commits: [{ id: 'm1' }] },
    { before: 'b0', after: '0000000000000000000000000000000000000000', commits: [] },
  ]) {
    const mutations = [];
    await markIssuesAwaitingRelease({
      github: markingGithub({ pulls: pullFor, mutations }),
      context: { repo: { owner: 'o', repo: 'r' }, payload },
      core: { info() {} },
    });
    assert.equal(mutations.length, payload.after === 'm1' ? 1 : 0);
  }
});

function closingGithub({
  issue, issues, comments = [], events = [], calls, released = SHIPPED,
  prereleases = [], compared = [],
}) {
  const tags = new Set(['1.0.0', '2.0.0', '3.0.0']);
  const listEvents = () => {};
  const listReleases = () => {};
  const listPullRequestsAssociatedWithCommit = () => {};
  const listComments = () => {};
  return {
    graphql: async () => ({ repository: { pullRequest: {
      closingIssuesReferences: {
        nodes: (issues || [issue]).map((node) => ({ repository: { nameWithOwner: 'o/r' }, ...node })),
        pageInfo: { hasNextPage: false },
      },
    } } }),
    paginate: async (method) => {
      if (method === listReleases) {
        return [
          { tag_name: '3.0.0', draft: false, published_at: '2026-03-01T00:00:00Z' },
          ...prereleases,
          ...RELEASES,
        ];
      }
      if (method === listPullRequestsAssociatedWithCommit) {
        return [{ number: 9, merged_at: '2026-01-15T00:00:00Z', merge_commit_sha: 'abc', labels: [] }];
      }
      if (method === listComments) return comments;
      if (method === listEvents) return events;
      throw new Error('Unexpected paginated method');
    },
    rest: {
      repos: {
        listReleases,
        listPullRequestsAssociatedWithCommit,
        getCommit: getTagCommit,
        compareCommitsWithBasehead: async ({ basehead }) => {
          compared.push(basehead);
          return containment(basehead, tags, released) || { data: {
            status: 'ahead', total_commits: 1, commits: [{ sha: 'abc' }],
          } };
        },
      },
      pulls: { get: getPull },
      issues: {
        listComments,
        listEvents,
        createComment: async (input) => calls.push(['comment', input]),
        update: async (input) => calls.push(['update', input]),
        removeLabel: async (input) => {
          calls.push(['remove', input]);
          const error = new Error('Label does not exist');
          error.status = 404;
          throw error;
        },
      },
    },
  };
}

async function closeWith({ tag = '2.0.0', ...options }) {
  const calls = [];
  await closeReleasedIssues({
    github: closingGithub({ ...options, calls }),
    context: { repo: { owner: 'o', repo: 'r' } },
    core: { info() {} },
    tag,
  });
  return calls;
}

test('release closes an issue whose marking run never happened', async () => {
  // A merge pushed with [skip ci], or released before its marking run finished.
  const calls = await closeWith({
    issue: { number: 42, state: 'OPEN', labels: { nodes: [] } },
  });
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
  assert.equal(calls[0][1].body, 'Released in 2.0.0.');
  assert.equal(calls[1][1].state, 'closed');
});

test('release leaves open an issue whose label was removed after marking', async () => {
  const calls = await closeWith({
    issue: { number: 42, state: 'OPEN', labels: { nodes: [] } },
    comments: [marker('2026-01-20T00:00:00Z')],
  });
  assert.deepEqual(calls, []);
});

test('release ignores an unlabelled issue that is already closed', async () => {
  const calls = await closeWith({
    issue: { number: 42, state: 'CLOSED', labels: { nodes: [] } },
  });
  assert.deepEqual(calls, []);
});

test('release never touches a same-numbered local issue for an external reference', async () => {
  for (const labels of [[], [{ name: 'awaiting-release' }]]) {
    const calls = await closeWith({
      issue: {
        number: 42,
        state: 'OPEN',
        labels: { nodes: labels },
        repository: { nameWithOwner: 'other/repo' },
      },
    });
    assert.deepEqual(calls, []);
  }
});

test('marking never labels a same-numbered local issue for an external reference', async () => {
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
  });
  github.graphql = async () => ({ repository: { pullRequest: {
    closingIssuesReferences: {
      nodes: [
        { number: 1, state: 'OPEN', labels: { nodes: [] }, repository: { nameWithOwner: 'other/repo' } },
        { number: 2, state: 'OPEN', labels: { nodes: [] }, repository: { nameWithOwner: 'O/R' } },
      ],
      pageInfo: { hasNextPage: false },
    },
  } } });
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc', commits: [{ id: 'abc' }] } },
    core: { info() {} },
  });
  assert.deepEqual(
    mutations.map(([kind, input]) => [kind, input.issue_number]),
    [['label', 2], ['comment', 2]],
  );
});

test('a marking rerun keeps the opt-out of a maintainer who removed the label', async () => {
  // Marked once, then the label was removed by hand to keep the issue open.
  // Marked after release 2, which marking treats as the latest one.
  const current = marker('2026-02-10T00:00:00Z');
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
    comments: [current],
  });
  github.graphql = async () => ({ repository: { pullRequest: {
    closingIssuesReferences: {
      nodes: [{ number: 42, state: 'OPEN', labels: { nodes: [] }, repository: { nameWithOwner: 'o/r' } }],
      pageInfo: { hasNextPage: false },
    },
  } } });
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc', commits: [{ id: 'abc' }] } },
    core: { info() {} },
  });
  assert.deepEqual(mutations, []);

  // Release 3, the one that follows, leaves the issue open as well.
  const calls = await closeWith({
    issue: { number: 42, state: 'OPEN', labels: { nodes: [] } },
    comments: [current],
    tag: '3.0.0',
  });
  assert.deepEqual(calls, []);
});

test('marking adds the label and comment to an issue marked for the first time', async () => {
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
  });
  github.graphql = async () => ({ repository: { pullRequest: {
    closingIssuesReferences: {
      nodes: [{ number: 42, state: 'OPEN', labels: { nodes: [] }, repository: { nameWithOwner: 'o/r' } }],
      pageInfo: { hasNextPage: false },
    },
  } } });
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc', commits: [{ id: 'abc' }] } },
    core: { info() {} },
  });
  assert.deepEqual(mutations.map(([kind]) => kind), ['label', 'comment']);
});

function issueGraphql(issue) {
  return async () => ({ repository: { pullRequest: {
    closingIssuesReferences: {
      nodes: [{ repository: { nameWithOwner: 'o/r' }, ...issue }],
      pageInfo: { hasNextPage: false },
    },
  } } });
}

async function markWith(options, issue) {
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
    ...options,
  });
  github.graphql = issueGraphql(issue);
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc', commits: [{ id: 'abc' }] } },
    core: { info() {} },
  });
  return mutations.map(([kind]) => kind);
}

const UNLABELLED = { number: 42, state: 'OPEN', labels: { nodes: [] } };

test('a reopened issue is marked and closed again for its next fix', async () => {
  // Marked for #5, which release 2 shipped; then reopened and fixed again.
  const shipped = marker('2026-01-20T00:00:00Z', BOT, 5);
  assert.deepEqual(await markWith({ comments: [shipped] }, UNLABELLED), ['label', 'comment']);
  // If that marking run was skipped, release 3 still closes it.
  const calls = await closeWith({ issue: UNLABELLED, comments: [shipped], tag: '3.0.0' });
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
});

test('a marker posted by someone else is not workflow state', async () => {
  for (const user of [{ login: 'someone', type: 'User' }, { login: 'github-actions[bot]', type: 'User' }]) {
    const forged = marker('2026-02-10T00:00:00Z', user);
    assert.deepEqual(await markWith({ comments: [forged] }, UNLABELLED), ['label', 'comment']);
    const calls = await closeWith({ issue: UNLABELLED, comments: [marker('2026-01-20T00:00:00Z', user)] });
    assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
  }
});

test('a bot comment that only quotes the marker is not workflow state', async () => {
  const quoted = { ...marker(), body: '> <!-- awaiting-release -->' };
  assert.deepEqual(await markWith({ comments: [quoted] }, UNLABELLED), ['label', 'comment']);
});

test('marking with no published release yet trusts any automation marker', async () => {
  assert.deepEqual(
    await markWith({ comments: [marker('2025-01-01T00:00:00Z')], releases: [] }, UNLABELLED),
    [],
  );
});

test('marking falls back to the payload when the old head cannot be compared', async () => {
  // A force push can leave `before` unknown (404) or unrelated (422).
  for (const status of [404, 422]) {
    const mutations = [];
    await markIssuesAwaitingRelease({
      github: markingGithub({
        pulls: pullFor,
        mutations,
        compare: async () => {
          const error = new Error('No common ancestor');
          error.status = status;
          throw error;
        },
      }),
      context: {
        repo: { owner: 'o', repo: 'r' },
        payload: { before: 'b0', after: 'm1', commits: [{ id: 'm1' }] },
      },
      core: { info() {} },
    });
    assert.equal(mutations.filter(([kind]) => kind === 'comment').length, 1);
  }
});

test('marking still fails on other comparison errors', async () => {
  const error = new Error('Server error');
  error.status = 500;
  await assert.rejects(
    markIssuesAwaitingRelease({
      github: markingGithub({ pulls: pullFor, mutations: [], compare: async () => { throw error; } }),
      context: {
        repo: { owner: 'o', repo: 'r' },
        payload: { before: 'b0', after: 'm1', commits: [{ id: 'm1' }] },
      },
      core: { info() {} },
    }),
    /Server error/,
  );
});

test('a fix merged between a release tag and its publication keeps its opt-out', async () => {
  // Release 2 was tagged on 01-31 and published on 02-01; the fix was merged
  // and marked in between, so it belongs to release 3's cycle.
  const between = marker('2026-01-31T12:00:00Z');
  assert.deepEqual(await markWith({ comments: [between] }, UNLABELLED), []);
  const calls = await closeWith({ issue: UNLABELLED, comments: [between], tag: '3.0.0' });
  assert.deepEqual(calls, []);
});

test('marking leaves alone an issue a release closed after it was listed', async () => {
  assert.deepEqual(await markWith({ issueState: 'closed' }, UNLABELLED), []);
});

test('a rerun after the release that shipped the fix keeps the opt-out', async () => {
  // Marked before release 2, label removed by hand, then release 2 shipped
  // the fix and the original push was rerun.
  const shipped = marker('2026-01-20T00:00:00Z');
  assert.deepEqual(await markWith({ comments: [shipped], released: ['abc'] }, UNLABELLED), []);
  // A new fix for the reopened issue, which the latest release doesn't
  // contain, is still marked.
  const earlier = marker('2026-01-20T00:00:00Z', BOT, 5);
  assert.deepEqual(await markWith({ comments: [earlier] }, UNLABELLED), ['label', 'comment']);
});

test('marking checks whether the latest release contains the merge commit', async () => {
  const compared = [];
  const mutations = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-01-01', merge_commit_sha: 'abc', labels: [] }],
    mutations,
    released: ['abc'],
  });
  const compareCommits = github.rest.repos.compareCommitsWithBasehead;
  github.rest.repos.compareCommitsWithBasehead = async (input) => {
    compared.push(input.basehead);
    return compareCommits(input);
  };
  const info = [];
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc', commits: [{ id: 'abc' }] } },
    core: { info: (message) => info.push(message) },
  });
  assert.deepEqual(compared, ['abc...2.0.0']);
  assert.deepEqual(mutations, []);
  assert.match(info.at(-1), /PR #9 already shipped in 2/);
});

test('a marker posted after a tag for a fix that release shipped is not current', async () => {
  // #5 merged before release 2 was tagged, but its marking run only finished
  // between the tag (01-31) and publication (02-01). Release 2 closed the
  // issue; it was reopened and #9 fixes it again.
  const late = marker('2026-01-31T12:00:00Z', BOT, 5);
  assert.deepEqual(await markWith({ comments: [late] }, UNLABELLED), ['label', 'comment']);
  const calls = await closeWith({ issue: UNLABELLED, comments: [late], tag: '3.0.0' });
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
});

test('a marker that names no PR falls back to the tag time', async () => {
  const unnamed = (createdAt) => ({ ...marker(createdAt), body: '<!-- awaiting-release -->\nAwaiting release.' });
  assert.deepEqual(await markWith({ comments: [unnamed('2026-02-10T00:00:00Z')] }, UNLABELLED), []);
  assert.deepEqual(
    await markWith({ comments: [unnamed('2026-01-20T00:00:00Z')] }, UNLABELLED),
    ['label', 'comment'],
  );
});

function released(tag, createdAt, user = BOT) {
  return { body: `Released in ${tag}.`, user, created_at: createdAt };
}

test('a rerun of release closing leaves open an issue reopened after it was closed', async () => {
  // Release 2 closed the never-marked issue, then a maintainer reopened it.
  const calls = await closeWith({
    issue: UNLABELLED,
    comments: [released('2.0.0', '2026-02-01T00:05:00Z')],
    events: [
      { event: 'closed', created_at: '2026-02-01T00:05:01Z' },
      { event: 'reopened', created_at: '2026-02-03T00:00:00Z' },
    ],
  });
  assert.deepEqual(calls, []);
});

test('a rerun of release closing retries a close that failed after its comment', async () => {
  const comments = [released('2.0.0', '2026-02-01T00:05:00Z')];
  // An earlier reopen, before this release's comment, doesn't count.
  const events = [{ event: 'reopened', created_at: '2026-01-10T00:00:00Z' }];
  const calls = await closeWith({ issue: UNLABELLED, comments, events });
  assert.deepEqual(calls.map(([kind]) => kind), ['update', 'remove']);
});

test('only automation\'s own release comment counts', async () => {
  // A user quoting the release text neither stands in for automation's
  // comment nor marks the issue as closed by this release.
  const quoted = released('2.0.0', '2026-02-01T00:05:00Z', { login: 'someone', type: 'User' });
  const calls = await closeWith({
    issue: UNLABELLED,
    comments: [quoted],
    events: [{ event: 'reopened', created_at: '2026-02-03T00:00:00Z' }],
  });
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
  assert.equal(calls[0][1].body, 'Released in 2.0.0.');
});

test('a rerun of an earlier release keeps a reopened issue marked for a later fix', async () => {
  // Release 2 closed the issue; it was reopened and a later fix labelled it.
  const calls = await closeWith({
    issue: { number: 42, state: 'OPEN', labels: { nodes: [{ name: 'awaiting-release' }] } },
    comments: [released('2.0.0', '2026-02-01T00:05:00Z')],
    events: [{ event: 'reopened', created_at: '2026-02-03T00:00:00Z' }],
  });
  assert.deepEqual(calls, []);
});

// The rolling nightly build: a prerelease published after release 2 whose
// tag follows master, so it has no entry in TAG_DATES.
const NIGHTLY = {
  tag_name: 'nightly', draft: false, prerelease: true, published_at: '2026-02-20T00:00:00Z',
};

test('a release closes the fixes since the last full release, not since a prerelease', async () => {
  const compared = [];
  const calls = await closeWith({
    tag: '3.0.0',
    issue: { number: 42, state: 'OPEN', labels: { nodes: [{ name: 'awaiting-release' }] } },
    comments: [marker('2026-02-10T00:00:00Z')],
    prereleases: [NIGHTLY],
    compared,
  });
  assert.equal(compared[0], '2.0.0...3.0.0');
  assert.ok(!compared.some((basehead) => basehead.includes('nightly')));
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
  assert.equal(calls[0][1].body, 'Released in 3.0.0.');
});

test('a prerelease that contains the fix does not stop it being marked', async () => {
  const mutations = [];
  const compared = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-02-10T00:00:00Z', merge_commit_sha: 'abc', labels: [] }],
    mutations,
    releases: [NIGHTLY, ...RELEASES],
  });
  // The nightly build has the fix; release 2 doesn't.
  github.rest.repos.compareCommitsWithBasehead = async ({ basehead }) => {
    compared.push(basehead);
    return { data: { status: basehead === 'abc...nightly' ? 'ahead' : 'behind' } };
  };
  github.rest.repos.getCommit = async ({ ref }) => (
    ref === 'nightly'
      ? { data: { commit: { committer: { date: '2026-02-19T00:00:00Z' } } } }
      : getTagCommit({ ref })
  );
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc' } },
    core: { info() {} },
  });
  assert.deepEqual(compared, ['abc...2.0.0']);
  assert.deepEqual(mutations.map(([kind]) => kind), ['comment']);
  assert.match(mutations[0][1].body, /The fix in #9 was merged/);
});

async function closeAsPartial(tag, prereleases) {
  const info = [];
  const calls = [];
  const github = closingGithub({
    issue: { number: 42, state: 'OPEN', labels: { nodes: [{ name: 'awaiting-release' }] } },
    comments: [marker('2026-02-10T00:00:00Z')],
    prereleases,
    calls,
  });
  github.graphql = async () => { throw new Error('A prerelease must not look up issues'); };
  await closeReleasedIssues({
    github,
    context: { repo: { owner: 'o', repo: 'r' } },
    core: { info: (message) => info.push(message) },
    tag,
  });
  assert.deepEqual(calls, []);
  return info;
}

test('publishing a prerelease closes nothing', async () => {
  const info = await closeAsPartial('3.0.0-rc.1', [
    { tag_name: '3.0.0-rc.1', draft: false, prerelease: true, published_at: '2026-02-25T00:00:00Z' },
  ]);
  assert.match(info[0], /3\.0\.0-rc\.1 is not a plain MAJOR\.MINOR\.PATCH release/);
  // A plain version ticked as a prerelease is one too.
  const ticked = await closeAsPartial('4.0.0', [
    { tag_name: '4.0.0', draft: false, prerelease: true, published_at: '2026-02-25T00:00:00Z' },
  ]);
  assert.match(ticked[0], /4\.0\.0 is a prerelease/);
});

test('a nightly release with its prerelease box unticked closes nothing', async () => {
  const info = await closeAsPartial('nightly', [{ ...NIGHTLY, prerelease: false }]);
  assert.match(info[0], /nightly is not a plain MAJOR\.MINOR\.PATCH release/);
});

test('a nightly release with its prerelease box unticked does not end a release cycle', async () => {
  // Published between releases 2 and 3: the cycle 3 closes still starts at 2.
  const compared = [];
  const calls = await closeWith({
    tag: '3.0.0',
    issue: { number: 42, state: 'OPEN', labels: { nodes: [{ name: 'awaiting-release' }] } },
    comments: [marker('2026-02-10T00:00:00Z')],
    prereleases: [{ ...NIGHTLY, prerelease: false }],
    compared,
  });
  assert.equal(compared[0], '2.0.0...3.0.0');
  assert.deepEqual(calls.map(([kind]) => kind), ['comment', 'update', 'remove']);
});

test('previous release selection skips releases whose tag is not a plain version', async () => {
  const releases = [
    { tag_name: '2.0.0', draft: false, published_at: '2026-03-03T00:00:00Z' },
    { tag_name: 'nightly', draft: false, prerelease: false, published_at: '2026-03-01T00:00:00Z' },
    { tag_name: 'v1.5.0', draft: false, published_at: '2026-02-20T00:00:00Z' },
    { tag_name: '1.0.0', draft: false, published_at: '2026-02-02T00:00:00Z' },
  ];
  const github = {
    paginate: async () => releases,
    rest: { repos: { listReleases() {} } },
  };
  assert.equal((await previousPublishedRelease(github, 'o', 'r', '2.0.0')).tag_name, '1.0.0');
});

test('a nightly release with its prerelease box unticked is not the latest release when marking', async () => {
  const mutations = [];
  const compared = [];
  const github = markingGithub({
    pulls: [{ number: 9, merged_at: '2026-02-10T00:00:00Z', merge_commit_sha: 'abc', labels: [] }],
    mutations,
    releases: [{ ...NIGHTLY, prerelease: false }, ...RELEASES],
  });
  github.rest.repos.compareCommitsWithBasehead = async ({ basehead }) => {
    compared.push(basehead);
    return { data: { status: basehead === 'abc...nightly' ? 'ahead' : 'behind' } };
  };
  await markIssuesAwaitingRelease({
    github,
    context: { repo: { owner: 'o', repo: 'r' }, payload: { after: 'abc' } },
    core: { info() {} },
  });
  assert.deepEqual(compared, ['abc...2.0.0']);
  assert.deepEqual(mutations.map(([kind]) => kind), ['comment']);
});
