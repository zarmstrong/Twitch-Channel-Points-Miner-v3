# AGENTS.md: workflows and release automation

Read the root [AGENTS.md](../AGENTS.md) first. Its release sections explain how versions, Release Please and release notes work. This file covers editing what's in `.github/`.

## Workflows

- `workflows/tests.yml` runs on pushes to `master`, on every pull request and on manual dispatch:
  - Black (on Python 3.13) and pytest (on Python 3.11 to 3.14).
  - pytest on Windows (`Python 3.14 (Windows)`), with the Python the Windows executables use. It isn't a required check, so it skips as a whole job on documentation-only changes.
  - The Node tests for the release scripts and for the dashboard's scripts (`tests/js/`).
  - Both Windows executables and the installer.

  Documentation-only pull requests skip the code work through the `changes` job. Keep that working when you add a job, and depend on `changes`:
  - A single job can skip itself with `if: ${{ !cancelled() && needs.changes.outputs.code != 'false' }}`.
  - A matrix job whose checks are required must keep running and skip its steps instead, as the `pytest` job does. A skipped matrix job never reports its expanded checks (`Python 3.11` and so on), so required checks stay pending.
  - A job that needs another job is skipped when that job fails, and a skipped required check counts as passing. Include `!cancelled()` in its `if:` and fail explicitly, as `windows_installer` does.
- `workflows/typecheck.yml` ("Type check") runs mypy on the opt-in modules in `pyproject.toml` on pushes to `master`, on every pull request and on manual dispatch. Documentation-only pull requests skip its steps through its own `changes` job, whose patterns must be kept in step with `tests.yml`. Its `mypy` job always runs and skips its steps instead of the whole job, so it can be made a required check.
- `actions/build-windows-exe` builds and smoke-tests one Windows executable. `tests.yml`, `release-please.yml` and `nightly.yml` all call it after checking out the source, so change the build steps there, not in a workflow. `tests.yml` and `release-please.yml` check the action out separately, into `automation/`, from the commit the workflow file came from: the source they build (a PR's head, or a release tag) may not contain it. `nightly.yml` builds the commit it runs on, so it uses the copy in its own checkout.
- `workflows/release-please.yml` creates releases and publishes the Docker image (through `deploy-docker.yml`) and the Windows files.
  - The publishing jobs depend on `resolve_release`, not on `release_please`. It runs even when `release_please` failed. When Release Please reports no new release, `scripts/release-resolve.js` publishes the manifest's release if its Docker notes block or Windows files are missing, whichever commit it is on: another run's Release Please can create it, since it reads `master`, and the release commit's own waiting run can be replaced by a newer push. Only the missing parts are published: Docker when the release has no Docker block, Windows when either file is missing, so a published image is never rebuilt over its version tag. A part whose publishing keeps failing is retried on every push until the next release merges: only the manifest's release is checked, so finish an older release by re-running its release commit's workflow run, which publishes whatever it is missing. A failed attempt of the release commit's own run, or any re-run, also closes the release's issues again (test: `node .github/scripts/release-resolve.test.js`). The Docker block is written only after every Docker step succeeded. Re-running the release commit's workflow run publishes a release whose first run stopped early.
  - The Windows files are added with `gh release upload --clobber`, which never writes the release body.
  - `deploy-docker.yml` doesn't build a version whose images are already on Docker Hub, so retrying a failed `latest`, description or notes step never replaces a published image. When only one of the two repositories has the version, it's copied to the other, and when they hold different builds of it (a `rebuild` that failed partway), `twitch-channel-points-miner` is copied over `twitch-channel-points-miner-v2`. A registry error other than "not found" fails the job instead of rebuilding. Dispatch it with `rebuild` to build one again. If that dispatch fails, dispatch it again: the release notes still hold the Docker block from the earlier publish, so the release workflow treats Docker as published and won't retry it.
  - The jobs run only on `master`, and `master` runs share one concurrency group (`release-please-refs/heads/master`), so two Release Please runs never edit a release body at once. Keep any job that writes the body inside this workflow, or give it the same protection. A manual dispatch of `deploy-docker.yml` runs outside this group, so don't start one while a Release Please run is in progress. Publishes of the same version, by hand or from a release run, queue in their own `deploy-docker-<version>` group, so two never both build it.
- `workflows/deploy-docker.yml` owns the `<!-- docker-image:start -->` / `<!-- docker-image:end -->` block in release notes. A job that runs alongside it must not write back a copy of the release body it read earlier, or the block can disappear.
- `workflows/nightly.yml` builds `master` once a day and publishes it as Docker's `nightly` tag and the rolling `nightly` prerelease (portable Windows build only). It must never touch what stable users get: `latest`, the Docker Hub description, or a release that isn't the `nightly` prerelease. A pull request that changes it, or its scripts, gets a dry run that builds without publishing. Publishing itself can only be tested on `master`: run it by hand with **publish** ticked.
- `workflows/mark-issues-awaiting-release.yml` labels issues fixed on `master` until a release ships them.

## Supply chain and secrets

- Actions are referenced by a major-version tag (`actions/checkout@v7`), and Dependabot updates them. Follow that for new ones.
- Give each job the narrowest `permissions:` it needs. Set `persist-credentials: false` on a new checkout that doesn't push.
- Pass untrusted values (tags, PR titles, inputs) to scripts through `env:`, never by expanding `${{ }}` inside `run:`.
- Never print tokens or write them to files that get uploaded.

## GitHub API retries

- Every `actions/github-script` step, in a workflow or a composite action under `actions/`, sets `retries: 3`, so one GitHub API error (a 5xx such as a GraphQL `504`, or a network error) doesn't fail the run. A 5xx is retried after about 1 s, 4 s and 9 s. `github-script-retries.test.js` fails on a step without it, so set it on any new step.
- `retry-exempt-status-codes` doesn't stop retries here: with `retries` set, `@octokit/plugin-retry` also retries 400, 401, 403, 404 and 422, immediately. Code that expects a 4xx (a 404 read as "missing", a 422 answering a duplicate create) still gets it, after three extra requests.
- A retry resends the same request without the checks the script ran before it, whatever its method. So a write that must not be repeated opts out with `request: { retries: 0 }`, and its job must be safe to re-run instead. `release-linked-issues.js` does this for all its writes (labels, comments, closing): a comment that was posted but answered with a 5xx would be posted twice, and a label or close a maintainer undid in the meantime would be redone. `release-pull-links.js` does it for its release-notes (`repos.updateRelease`) and release-PR body (`pulls.update`) writes, which would otherwise resend an old body over an edit made in between.
- A step that runs a script from a release tag doesn't set `retries`, because an older tag's script has none of these opt-outs. That's `Close issues included in the release` in `release-please.yml`. The test lists it; add any new such step there.
- The other writes are in `nightly-release.js` and repeat safely: `updateRelease` and `updateRef` resend the same values to the `nightly` release and tag inside the workflow's concurrency group, and the last step replaces the nightly notes whole anyway. `createRelease` and `createRef` answer a repeat with 422, which the script already handles: it reads the release or tag again and carries on.

## Release scripts

- `scripts/release-linked-issues.js` closes issues a release ships. A release cycle runs from one full release to the next. A full release is one that isn't a GitHub prerelease and has a plain `MAJOR.MINOR.PATCH` tag. Anything else, such as the nightly build, doesn't end a cycle and closes no issues, even if someone unticks its prerelease box.
- `scripts/release-pull-links.js` relinks PR references in release notes.
- `scripts/docker-latest-tag.js` decides whether a Docker publish moves `latest` and the Docker Hub description. Only the newest plain `MAJOR.MINOR.PATCH` tag does, so a prerelease or an older release published again leaves them alone. `deploy-docker.yml` checks it out from the workflow's commit, because an older release tag doesn't contain it.
- `scripts/nightly-plan.js` decides whether a nightly run builds and whether it publishes.
- `scripts/nightly-release.js` runs the publishing steps. The nightly release records, in a block at the top of its notes, which run has started publishing which commit; the last step removes it. Publishing jobs check that block, not only the plan, because "Re-run failed jobs" on an old run re-runs neither the plan nor the first step. Keep every step that publishes behind `assertPublishing`.
  - A run doesn't publish a commit older than one already published or being published, or a commit that the latest full release contains but isn't the release commit. This keeps a re-run from before a release from putting `nightly` behind `latest`. The latest full release is the highest plain `MAJOR.MINOR.PATCH` among the tags (the one Docker's `latest` follows) and the published releases that aren't prereleases, not GitHub's latest release, which can be set by hand. When its tag can't be found (a release whose tag was deleted), every run that would publish fails, red, until the tag is restored; a run with nothing new to publish still skips. The highest published full release and every plain tag at or above it are checked as well, so a plain tag made by hand with no release can't hide the version Docker's `latest` is on. The plan, the first step and the Docker job check this; the last job, after the Docker push, doesn't, so the image and the download stay on the same build. Releases are published by another workflow, outside the nightly's concurrency group, so a release published after the Docker job's check isn't caught: `nightly` then stays on that build until something is merged after the release, as it does when a release follows a nightly build. A Docker job that pushed and then failed, re-run after a release, is refused; the next nightly run publishes again.
  - A draft `nightly` release (left over, or turned back into a draft by hand) is published by the first step instead of being created again, which GitHub would refuse with `422 already_exists`. `getReleaseByTag` never returns drafts, so they are looked up in the release list. Drafts are only listed for a token that can write contents, so the plan job and the Docker job, which can only read, don't see them: a release turned back into a draft during a run fails its Docker job, and "Re-run all jobs" or the next nightly run publishes it again. The plan's "nothing merged since the release" skip only applies when it sees a finished build (the published nightly release, its download, and a tag on the commit its notes name) and when the version tag has a published full release, not only a tag.
  - Every release write sends `target_commitish: master`, not a commit, and the first step creates a missing `nightly` tag itself. GitHub refuses to write a release whose target commit (the one sent, or else the one it holds) changes a workflow file compared with the default branch, and the workflow's `GITHUB_TOKEN` can never be allowed to. Creating or moving the tag to the built commit may meet the same refusal when a workflow file changed on `master` after that commit, which only a run whose commit is no longer `master`'s head can hit. The first step writes its "being published" note before it creates a missing tag (on the first night there is no release yet, so none), so the release keeps that note, and the next run publishes again.
- `scripts/nightly_version.py` computes the nightly version (`3.22.0+nightly.20261119.795629a`) and stamps it into the build's checkout. It is Python because the Windows and Docker builds both run it; its tests are in `tests/test_nightly_version.py`.

Each JavaScript one has a `*.test.js` file using Node's built-in test runner:

```
node .github/scripts/release-linked-issues.test.js
node .github/scripts/release-pull-links.test.js
node .github/scripts/docker-latest-tag.test.js
node .github/scripts/nightly-plan.test.js
node .github/scripts/nightly-release.test.js
node .github/scripts/github-script-retries.test.js
```

The scripts receive `github`, `context` and `core` from `actions/github-script`. Tests pass fakes, so they run offline. Add a test with any behaviour change.

## Validating workflow changes

There is no local runner for workflows. At minimum, check the YAML parses, then review the expressions by hand, including the skip rules above. Say in the pull request what could only be verified on GitHub.
