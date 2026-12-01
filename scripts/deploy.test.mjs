import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import {
  assertTargetCompatibility, workspaceDiffersFromSaved, checkpointPublication, helperArguments, notebookInputsFingerprint,
  restoreRunTargets, sourceFingerprint, rayfinAppsForLane,
} from "./deploy.mjs";

test("auth gate covers every Rayfin app the lane uses, so no sign-in appears mid-run", () => {
  assert.deepEqual(rayfinAppsForLane("all"), ["apps/lp-rayfin-app", "apps/predictive-maintenance-dashboard"]);
  assert.deepEqual(rayfinAppsForLane("analytics"), ["apps/predictive-maintenance-dashboard"]);
  assert.deepEqual(rayfinAppsForLane("ml"), []);
});

function fixture(t) {
  const run = fs.mkdtempSync(path.join(os.tmpdir(), "logpulse-checkpoints-"));
  t.after(() => fs.rmSync(run, { recursive: true, force: true }));
  return run;
}

test("publication is durable before execution and skipped only after verification", async (t) => {
  const run = fixture(t);
  let state = {};
  let published = 0;
  let verified = 0;
  let input = "v1";
  const publish = async () => {
    assert.equal(JSON.parse(fs.readFileSync(path.join(run, "run.json"))).checkpoints.app.status, "running");
    published += 1;
    return { id: "app" };
  };
  const verify = async (result) => {
    assert.equal(result.id, "app");
    verified += 1;
  };
  await checkpointPublication(run, state, "app", () => ({ input }), publish, verify);
  state = JSON.parse(fs.readFileSync(path.join(run, "run.json")));
  await checkpointPublication(run, state, "app", () => ({ input }), publish, verify);
  assert.equal(published, 1);
  assert.equal(verified, 2);
  input = "v2";
  await checkpointPublication(run, state, "app", () => ({ input }), publish, verify);
  assert.equal(published, 2);
});

test("a failed post-publication health check resumes verification without republishing", async (t) => {
  const run = fixture(t);
  const state = {};
  let publications = 0;
  const publish = async () => { publications += 1; return { id: "app" }; };
  await assert.rejects(checkpointPublication(run, state, "app", () => "v1", publish,
    async () => { throw new Error("temporary health failure"); }), /health failure/);
  const resumed = JSON.parse(fs.readFileSync(path.join(run, "run.json")));
  await checkpointPublication(run, resumed, "app", () => "v1", publish, async () => {});
  assert.equal(publications, 1);
  assert.equal(resumed.checkpoints.app.status, "complete");
});

test("an uncertain publication is not retried implicitly, including after an input change", async (t) => {
  const run = fixture(t);
  const state = {};
  let attempts = 0;
  await assert.rejects(checkpointPublication(run, state, "app", () => "v1",
    async () => { attempts += 1; throw new Error("lost response"); }, async () => {}), /lost response/);
  const publish = async () => { attempts += 1; return { id: "app" }; };
  await assert.rejects(checkpointPublication(run, state, "app", () => "v2", publish, async () => {}),
    /--retry-publication/);
  assert.equal(attempts, 1);
  await checkpointPublication(run, state, "app", () => "v2", publish, async () => {}, true);
  assert.equal(attempts, 2);
});

test("remote identity conflicts stop instead of republishing a completed app", async (t) => {
  const run = fixture(t);
  const state = {};
  let attempts = 0;
  const publish = async () => { attempts += 1; return { id: "app" }; };
  await checkpointPublication(run, state, "app", () => "v1", publish, async () => {});
  await assert.rejects(checkpointPublication(run, state, "app", () => "v1", publish,
    async () => { throw new Error("wrong item"); }), /wrong item/);
  assert.equal(attempts, 1);
});

test("malformed publication records never authorize another publication", async (t) => {
  const run = fixture(t);
  let published = false;
  const publish = async () => { published = true; };
  await assert.rejects(checkpointPublication(run, { checkpoints: [] }, "app",
    () => "v1", publish, async () => {}), /Malformed/);
  await assert.rejects(checkpointPublication(run, { checkpoints: { app: { status: "done" } } }, "app",
    () => "v1", publish, async () => {}), /Malformed/);
  assert.equal(published, false);
});

test("source fingerprints ignore generated dependencies and credentials but track application inputs", (t) => {
  const root = fixture(t);
  fs.mkdirSync(path.join(root, "src"));
  fs.writeFileSync(path.join(root, "src", "app.ts"), "v1");
  const before = sourceFingerprint(root, ["."]);
  fs.mkdirSync(path.join(root, "node_modules"));
  fs.writeFileSync(path.join(root, "node_modules", "package.json"), "generated");
  fs.writeFileSync(path.join(root, ".env.local"), "not-a-real-credential");
  fs.writeFileSync(path.join(root, "app.tsbuildinfo"), "generated");
  assert.equal(sourceFingerprint(root, ["."]), before);
  fs.writeFileSync(path.join(root, "src", "app.ts"), "v2");
  assert.notEqual(sourceFingerprint(root, ["."]), before);
});

test("saved target conflicts are rejected and helper state is isolated per run", () => {
  assert.throws(() => assertTargetCompatibility(
    { tenant_id: "one", workspace: { id: "a" } },
    { tenant_id: "one", workspace: { id: "b" } },
  ), /workspace.id conflicts/);
  const run = path.join(os.tmpdir(), "run");
  const args = helperArguments(run, "run_notebooks.py", ["--only", "00_load_pilot"]);
  assert.deepEqual(args.slice(0, 2), ["--only", "00_load_pilot"]);
  assert.equal(args[args.indexOf("--targets") + 1], path.join(run, "targets.json"));
  assert.equal(args[args.indexOf("--checkpoint") + 1], path.join(run, "checkpoints", "run_notebooks.json"));
});

test("helper-created identities survive a crash before run.json is updated", (t) => {
  const run = fixture(t);
  const state = { targets: { tenant_id: "one", workspace: { id: "a" }, items: {} } };
  fs.writeFileSync(path.join(run, "targets.json"), JSON.stringify({
    ...state.targets, items: { analytics_model: { id: "created-before-interruption" } },
  }));
  restoreRunTargets(run, state);
  assert.equal(state.targets.items.analytics_model.id, "created-before-interruption");
});

test("notebook execution inputs use verified content, not upload attempt status", () => {
  const artifacts = { state: "verified", files: {
    "Files/pilot/data": { sha256: "a".repeat(64), readback_verified: true, state: "uploaded" },
    "Files/wheels/runtime.whl": { sha256: "b".repeat(64), readback_verified: true, state: "uploaded" },
  } };
  const source = { state: "verified", config: { sha256: "c".repeat(64) },
    app_source: { sql_database: { id: "sql" } } };
  const before = notebookInputsFingerprint(artifacts, source);
  artifacts.files["Files/pilot/data"].state = "checkpoint-reused";
  assert.equal(notebookInputsFingerprint(artifacts, source), before);
  source.config.sha256 = "d".repeat(64);
  assert.notEqual(notebookInputsFingerprint(artifacts, source), before);
  artifacts.files["Files/pilot/data"].readback_verified = false;
  assert.throws(() => notebookInputsFingerprint(artifacts, source), /Missing verified artifact/);
});

test("a workspace name that differs from the saved targets is detected after a hand-edited .env", () => {
  const saved = { workspace: { name: "Old", id: "a" } };
  assert.equal(workspaceDiffersFromSaved("New", saved), true);
  assert.equal(workspaceDiffersFromSaved("Old", saved), false);
  assert.equal(workspaceDiffersFromSaved("New", {}), false);
});

test("answers piped ahead of their prompts are all delivered in order", () => {
  const script = 'import { ask } from "./scripts/deploy.mjs";' +
    'const out = []; for (let i = 0; i < 4; i += 1) out.push(await ask(""));' +
    'console.log(JSON.stringify(out));';
  const result = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: path.resolve(import.meta.dirname, ".."), input: "a\nb\nc\nd\n", encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), '["a","b","c","d"]');
});
