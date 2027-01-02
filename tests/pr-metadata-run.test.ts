import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

const run: any = require("../actions/pr-metadata/run.cjs");

const TESTED = "- [x] I've built and run the app locally and verified it.";
const UNTESTED = "- [ ] I've built and run the app locally and verified it.";

beforeEach(() => {
  process.env.AREA_RULES = "[]";
  process.env.COMMENT_MARKER = "<!-- m -->";
  process.env.TESTED_BOX = "I've built and run the app locally";
  process.env.APP_PATHS = JSON.stringify(["^App/", "^packages/[^/]+/Sources/"]);
});

/** Runs the action on one pull request and returns what it did to it, in order. */
async function outcome(pr: object, { files = [{ filename: "App/Bar.swift" }] as object[], labels = [] as string[], event = {}, refuses = "" } = {}) {
  const calls: string[] = [];
  const names = new Set(labels);
  const current = { number: 1, state: "open", title: "fix: a thing", body: UNTESTED, ...pr };
  const rest = {
    issues: {
      listLabelsOnIssue: () => [...names].map((name) => ({ name })),
      addLabels: (args: any) => args.labels.forEach((name: string) => names.add(name)),
      removeLabel: (args: any) => {
        if (!names.delete(args.name)) throw Object.assign(new Error("gone"), { status: 404 });
      },
      listComments: () => [],
      createComment: (args: any) => calls.push(args.body.includes("isn't ticked") ? "explain" : "comment"),
    },
    pulls: {
      get: () => ({ data: current }),
      listFiles: () => files,
      update: (args: any) => {
        if (args.state === refuses) throw Object.assign(new Error("refused"), { status: 422 });
        calls.push(args.state);
      },
    },
  };
  let failed = false;
  const running = run({
    github: { rest, paginate: async (list: any, args: any) => list(args) },
    context: {
      repo: { owner: "o", repo: "r" },
      payload: { pull_request: { ...current, ...event } },
    },
    core: { info() {}, setFailed: () => (failed = true) },
  });
  await running.catch(() => (failed = true));
  return { calls, failed, isMarked: names.has("untested") };
}

test("a change to the app nobody ran is explained, then closed", async () => {
  assert.deepEqual(await outcome({}), { calls: ["explain", "closed"], failed: true, isMarked: true });
});

test("a tested change stays open, also with a curly apostrophe", async () => {
  for (const body of [TESTED, TESTED.replace("'", "’")]) {
    assert.deepEqual(await outcome({ body }), { calls: ["comment"], failed: false, isMarked: false });
  }
});

test("a description without the box counts as untested", async () => {
  assert.deepEqual((await outcome({ body: null })).calls, ["explain", "closed"]);
});

test("drafts and changes outside the app stay open", async () => {
  assert.deepEqual((await outcome({ draft: true })).calls, ["comment"]);
  const files = [{ filename: "README.md" }, { filename: "packages/Kit/Tests/KitTests.swift" }];
  assert.deepEqual((await outcome({}, { files })).calls, ["comment"]);
});

test("a file moved out of the app still counts", async () => {
  const files = [{ filename: "old/Bar.swift", previous_filename: "App/Bar.swift" }];
  assert.deepEqual((await outcome({}, { files })).calls, ["explain", "closed"]);
});

test("a box ticked while the action was closing still reopens it", async () => {
  const result = await outcome({ state: "closed", body: TESTED }, { labels: ["untested"], event: { state: "open" } });
  assert.deepEqual(result.calls, ["open", "comment"]);
});

test("ticking the box reopens what the action closed", async () => {
  const result = await outcome({ state: "closed", body: TESTED }, { labels: ["untested"] });
  assert.deepEqual(result, { calls: ["open", "comment"], failed: false, isMarked: false });
});

test("a pull request closed by someone, merged or still untested is left alone", async () => {
  assert.deepEqual((await outcome({ state: "closed", body: TESTED })).calls, []);
  assert.deepEqual((await outcome({ state: "closed" }, { labels: ["untested"] })).calls, []);
  const merged = { state: "closed", merged: true, body: TESTED };
  assert.deepEqual((await outcome(merged, { labels: ["untested"] })).calls, []);
});

test("nothing is closed when the repo does not ask for it", async () => {
  process.env.TESTED_BOX = "";
  assert.deepEqual((await outcome({})).calls, ["comment"]);
  assert.deepEqual((await outcome({}, { labels: ["untested"] })).isMarked, true);
  assert.deepEqual((await outcome({ state: "closed", body: TESTED }, { labels: ["untested"] })).calls, []);
});

test("a pull request GitHub won't reopen gets told why", async () => {
  const result = await outcome({ state: "closed", body: TESTED }, { labels: ["untested"], refuses: "open" });
  assert.deepEqual(result, { calls: ["comment"], failed: true, isMarked: true });
});

test("a pull request it failed to close isn't marked as closed by it", async () => {
  const result = await outcome({}, { refuses: "closed" });
  assert.deepEqual(result, { calls: ["explain"], failed: true, isMarked: false });
});
