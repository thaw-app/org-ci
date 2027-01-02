// Labels a pull request and checks its shape. Called by actions/github-script
// with its github, context and core; reads its settings from the environment.

const lib = require('./lib.cjs');

const flag = (name) => (process.env[name] || '').toLowerCase() === 'true';

// Marks a pull request this action closed, so it reopens only those.
const UNTESTED_LABEL = 'untested';

/** The names of the labels on the pull request right now. */
async function labelNames(github, target) {
  const labels = await github.paginate(github.rest.issues.listLabelsOnIssue, target);
  return labels.map((l) => l.name);
}

/** The paths the pull request changes, with both paths of a renamed file. */
async function changedPaths(github, pr, target) {
  const files = await github.paginate(github.rest.pulls.listFiles, {
    owner: target.owner,
    repo: target.repo,
    pull_number: pr.number,
    per_page: 100,
  });
  return files.flatMap((file) => [file.filename, file.previous_filename].filter(Boolean));
}

/** Adds and removes labels so the pull request matches its template and paths. */
async function syncLabels(github, pr, target, paths, rules) {
  const { toAdd, toRemove } = lib.labelChanges(pr.body || '', paths, rules);

  const existing = new Set(await labelNames(github, target));

  const addList = [...toAdd].filter((l) => !existing.has(l));
  if (addList.length > 0) {
    await github.rest.issues.addLabels({ ...target, labels: addList });
  }

  await Promise.all(
    [...toRemove]
      .filter((label) => existing.has(label))
      .map((label) => removeLabel(github, target, label)),
  );
}

async function removeLabel(github, target, name) {
  try {
    await github.rest.issues.removeLabel({ ...target, name });
  } catch (error) {
    // Someone, or another run, took the label off first.
    if (error.status !== 404) throw error;
  }
}

/** Updates the bot comment that starts with the marker, or creates it. */
async function upsertComment(github, target, marker, body) {
  const { owner, repo } = target;
  const comments = await github.paginate(github.rest.issues.listComments, {
    ...target,
    per_page: 100,
  });
  // A comment that only quotes the marker further down is someone else's.
  const botComment = comments.find(
    (c) => c.user?.type === 'Bot' && (c.body || '').startsWith(marker),
  );
  if (botComment) {
    await github.rest.issues.updateComment({ owner, repo, comment_id: botComment.id, body });
  } else {
    await github.rest.issues.createComment({ ...target, body });
  }
}

/** The pull request's commits, fetched only when sign-offs are checked. */
function commitsFor(github, pr, target, options) {
  if (!options.requireSignoff) return [];
  return github.paginate(github.rest.pulls.listCommits, {
    owner: target.owner,
    repo: target.repo,
    pull_number: pr.number,
    per_page: 100,
  });
}

module.exports = async function run({ github, context, core }) {
  if (!context.payload.pull_request) return;

  const { owner, repo } = context.repo;
  // Read it now: an earlier run may have closed it since this event was sent.
  const { data: pr } = await github.rest.pulls.get({
    owner,
    repo,
    pull_number: context.payload.pull_request.number,
  });
  const target = { owner, repo, issue_number: pr.number };

  // Translation sync and dependency bot PRs carry their own bodies, with no
  // template checkboxes. Both are matched by branch, repo or verified login,
  // never by title, which a fork could set.
  if (lib.isTranslationSync(pr, `${owner}/${repo}`, process.env.TRANSLATION_SYNC_BRANCH || '')) {
    core.info('Skipping PR metadata for translation sync PR.');
    return;
  }
  if (lib.isDependencyBot(pr)) {
    core.info(`Skipping PR metadata for bot dependency PR (${pr.user.login}).`);
    return;
  }

  const isClosed = pr.state === 'closed';
  if (isClosed && (pr.merged || !(await labelNames(github, target)).includes(UNTESTED_LABEL))) {
    core.info('Skipping PR metadata for a closed PR.');
    return;
  }

  const paths = await changedPaths(github, pr, target);
  const testedBox = process.env.TESTED_BOX || '';
  const appPaths = lib.compileAppPaths(JSON.parse(process.env.APP_PATHS || '[]'));
  const isUntested = lib.isUntested(pr, paths, { testedBox, appPaths });
  if (isClosed && isUntested) return;
  if (isClosed) await github.rest.pulls.update({ owner, repo, pull_number: pr.number, state: 'open' });
  if (!isUntested) await removeLabel(github, target, UNTESTED_LABEL);

  const rules = lib.compileAreaRules(JSON.parse(process.env.AREA_RULES || '[]'));
  await syncLabels(github, pr, target, paths, rules);

  const options = {
    maintainerOnlyBase: process.env.MAINTAINER_ONLY_BASE || '',
    contributorBase: process.env.CONTRIBUTOR_BASE || '',
    titleExampleScope: process.env.TITLE_EXAMPLE_SCOPE || 'settings',
    requireCloses: flag('REQUIRE_CLOSES'),
    requireSignoff: flag('REQUIRE_SIGNOFF'),
  };
  const commits = await commitsFor(github, pr, target, options);
  const { failures, warnings } = lib.conventionFindings(pr, commits, options);
  if (isUntested) {
    failures.unshift(
      `This PR changes the app, but "${testedBox}" isn't ticked, so it was closed. Run the app, check your change, then tick the box in the description: the PR reopens by itself.`,
    );
    await github.rest.issues.addLabels({ ...target, labels: [UNTESTED_LABEL] });
  }

  const marker = process.env.COMMENT_MARKER;
  const body = lib.summaryComment({
    marker,
    labels: await labelNames(github, target),
    failures,
    warnings,
    author: pr.user?.login || '',
  });
  await upsertComment(github, target, marker, body);
  // Last, so the reason is already there when the author hears of it.
  if (isUntested) await github.rest.pulls.update({ owner, repo, pull_number: pr.number, state: 'closed' });

  if (warnings.length > 0) {
    await core.summary
      .addHeading('PR size heads-up')
      .addList(warnings)
      .addRaw('_Informational only, does not block merge._')
      .write();
  }

  if (failures.length > 0) {
    core.setFailed(failures.join('\n'));
  } else {
    core.info('PR conventions checks passed.');
  }
};
