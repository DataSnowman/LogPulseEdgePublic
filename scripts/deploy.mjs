import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const RUN_ROOT = path.join(ROOT, "fabric", "build", "deployments");
const LANES = new Set(["all", "foundation", "app", "ml", "analytics"]);
let activeResumeCommand = null;

// One shared reader for every prompt: answers typed or piped ahead of a question stay queued instead of being dropped.
let promptInterface = null;
let promptLines = null;
export async function ask(question) {
  if (!promptLines) {
    promptInterface = readline.createInterface({ input: process.stdin });
    promptLines = promptInterface[Symbol.asyncIterator]();
  }
  // Input can end (piped EOF) before the next question; a closed reader just yields empty answers.
  const open = () => !promptInterface.closed;
  if (open()) promptInterface.resume();
  process.stdout.write(question);
  const { value, done } = await promptLines.next();
  if (open()) promptInterface.pause();
  return done ? "" : value;
}

function fail(message) {
  console.error(`ERROR: ${message}`);
  if (activeResumeCommand) console.error(`Resume: ${activeResumeCommand}`);
  process.exit(1);
}

function sha256(file) {
  return crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
}

export function readLiteralEnv(file) {
  if (!fs.existsSync(file)) return {};
  const values = {};
  for (const [index, raw] of fs.readFileSync(file, "utf8").split(/\r?\n/).entries()) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const match = /^([A-Z][A-Z0-9_]*)=(.*)$/.exec(line);
    if (!match) throw new Error(`${file}:${index + 1}: expected a literal KEY=VALUE line`);
    const [, key, rawValue] = match;
    const value = rawValue.trim();
    if (value.startsWith("'") || value.startsWith("\"") || value.endsWith("'") || value.endsWith("\"")) {
      throw new Error(`${file}:${index + 1}: values must be unquoted literals`);
    }
    if (Object.hasOwn(values, key)) throw new Error(`${file}:${index + 1}: duplicate key ${key}`);
    values[key] = value;
  }
  return values;
}

const ENV_PROMPTS = [
  ["FABRIC_TENANT_ID", "Fabric tenant ID (GUID)"],
  ["FABRIC_CAPACITY_NAME", "Existing active Fabric capacity name"],
  ["FABRIC_WORKSPACE_NAME", "Workspace name (new or existing)"],
  ["ML_LAKEHOUSE_NAME", "Lakehouse name"],
];

// Prompt for the four deployment values (current .env values are the defaults), then write
// .env, creating it if missing. A changed workspace archives the saved targets from the old one.
async function ensureEnv(assumeYes, overrides = {}) {
  const envFile = path.join(ROOT, ".env");
  const current = fs.existsSync(envFile) ? readLiteralEnv(envFile) : {};
  const complete = ENV_PROMPTS.every(([key]) => current[key]);
  const given = Object.fromEntries(Object.entries(overrides).filter(([, value]) => value));
  const hasFlags = Object.keys(given).length > 0;
  // Values passed as flags (agent shells without a TTY, CI) replace the prompts; the rest keep their .env values.
  if (!hasFlags && (!process.stdin.isTTY || (assumeYes && complete))) return { prompted: false, workspaceChanged: false };
  const values = {};
  if (hasFlags) {
    for (const [key] of ENV_PROMPTS) {
      values[key] = given[key] || current[key] || "";
      if (!values[key]) throw new Error(`${key} is required; pass it as a flag or add it to .env`);
    }
    console.log("Using deployment values passed as flags (confirmed in the CLI prompt).");
  } else {
    for (const [key, label] of ENV_PROMPTS) {
      const fallback = current[key] || "";
      const answer = (await ask(`${label}${fallback ? ` [${fallback}]` : ""}: `)).trim();
      values[key] = answer || fallback;
      if (!values[key]) throw new Error(`${key} is required`);
    }
  }
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(values.FABRIC_TENANT_ID)) {
    throw new Error("FABRIC_TENANT_ID must be a GUID");
  }
  const changed = ENV_PROMPTS.some(([key]) => values[key] !== current[key]);
  if (changed) {
    const lines = fs.existsSync(envFile) ? fs.readFileSync(envFile, "utf8").split(/\r?\n/) : [];
    const written = new Set();
    const updated = lines.map((line) => {
      const key = line.split("=")[0].trim();
      if (!Object.hasOwn(values, key) || line.trim().startsWith("#")) return line;
      written.add(key);
      return `${key}=${values[key]}`;
    });
    for (const key of Object.keys(values)) if (!written.has(key)) updated.push(`${key}=${values[key]}`);
    fs.writeFileSync(envFile, `${updated.join("\n").replace(/\n+$/, "")}\n`, "utf8");
    console.log("Saved .env.");
  }
  const workspaceChanged = Boolean(current.FABRIC_WORKSPACE_NAME) &&
    current.FABRIC_WORKSPACE_NAME !== values.FABRIC_WORKSPACE_NAME;
  return { prompted: true, workspaceChanged };
}

export function workspaceDiffersFromSaved(workspaceName, saved) {
  const savedName = saved?.workspace?.name || saved?.app_workspace?.name;
  return Boolean(workspaceName && savedName && workspaceName !== savedName);
}

// Catches a hand-edited .env: the saved targets still name the old workspace even though no prompt saw the change.
function savedTargetsNameOtherWorkspace() {
  const envFile = path.join(ROOT, ".env");
  const saved = path.join(ROOT, "fabric", "config", "targets.local.json");
  if (!fs.existsSync(envFile) || !fs.existsSync(saved)) return false;
  return workspaceDiffersFromSaved(readLiteralEnv(envFile).FABRIC_WORKSPACE_NAME, JSON.parse(fs.readFileSync(saved, "utf8")));
}

function archiveSavedTargets() {
  const saved = path.join(ROOT, "fabric", "config", "targets.local.json");
  if (!fs.existsSync(saved)) return;
  const backup = `${saved}.bak-${Date.now()}`;
  fs.renameSync(saved, backup);
  console.log(`Workspace changed: archived saved targets to ${path.basename(backup)}.`);
}

export function collectConfig() {
  const sources = [
    path.join(ROOT, ".env"),
    path.join(ROOT, "variables.env"),
    path.join(ROOT, "fabric", "config", "variables.env"),
  ];
  const values = {};
  const origins = {};
  for (const file of sources) {
    if (!fs.existsSync(file)) continue;
    for (const [key, value] of Object.entries(readLiteralEnv(file))) {
      if (value && values[key] && values[key] !== value) {
        throw new Error(`Conflicting ${key} selectors in ${origins[key]} and ${file}; no files changed`);
      }
      if (value || !Object.hasOwn(values, key)) {
        values[key] = value;
        origins[key] = file;
      }
    }
  }
  const tenant = values.FABRIC_TENANT_ID;
  if (!tenant) throw new Error("FABRIC_TENANT_ID is required in root .env");
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(tenant)) {
    throw new Error("FABRIC_TENANT_ID must be a GUID");
  }
  const required = [
    ["FABRIC_CAPACITY_NAME", "FABRIC_CAPACITY_ID"],
    ["ML_LAKEHOUSE_NAME", "ML_LAKEHOUSE_ID"],
  ];
  for (const [name, id] of required) {
    if (!values[name] && !values[id]) throw new Error(`Missing required target: ${name} or ${id}`);
  }
  let workspaceName = values.FABRIC_WORKSPACE_NAME || null;
  let workspaceId = values.FABRIC_WORKSPACE_ID || null;
  if (!workspaceName && values.APP_WORKSPACE_NAME && values.ML_WORKSPACE_NAME) {
    if (values.APP_WORKSPACE_NAME !== values.ML_WORKSPACE_NAME) {
      throw new Error("APP_WORKSPACE_NAME and ML_WORKSPACE_NAME conflict; use FABRIC_WORKSPACE_NAME");
    }
    workspaceName = values.APP_WORKSPACE_NAME;
  }
  if (!workspaceId && values.APP_WORKSPACE_ID && values.ML_WORKSPACE_ID) {
    if (values.APP_WORKSPACE_ID !== values.ML_WORKSPACE_ID) {
      throw new Error("APP_WORKSPACE_ID and ML_WORKSPACE_ID conflict; use FABRIC_WORKSPACE_ID");
    }
    workspaceId = values.APP_WORKSPACE_ID;
  }
  if (!workspaceName && !workspaceId) throw new Error("Missing required target: FABRIC_WORKSPACE_NAME or FABRIC_WORKSPACE_ID");
  const workspace = { name: workspaceName, id: workspaceId };
  return {
    tenant_id: tenant,
    capacity: { name: values.FABRIC_CAPACITY_NAME || null, id: values.FABRIC_CAPACITY_ID || null },
    workspace,
    app_workspace: { ...workspace },
    ml_workspace: { ...workspace },
    lakehouse: { name: values.ML_LAKEHOUSE_NAME || null, id: values.ML_LAKEHOUSE_ID || null, enable_schemas: true },
    items: {},
    links: {},
  };
}

function command(commandName, args, options = {}) {
  const result = spawnSync(commandName, args, {
    cwd: options.cwd || ROOT,
    encoding: "utf8",
    stdio: options.capture ? "pipe" : "inherit",
    shell: options.shell || (process.platform === "win32" && commandName.endsWith(".cmd")),
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(`${commandName} exited ${result.status}${result.stderr ? `: ${result.stderr.trim()}` : ""}`);
  }
  return options.capture ? result.stdout.trim() : "";
}

function azExecutable() {
  return process.platform === "win32" ? "az.cmd" : "az";
}

function which(name) {
  const probe = process.platform === "win32"
    ? spawnSync("where.exe", [name], { encoding: "utf8" })
    : spawnSync("sh", ["-c", `command -v ${name}`], { encoding: "utf8" });
  return probe.status === 0 ? probe.stdout.trim().split(/\r?\n/)[0] : null;
}

function nodeMajor() {
  const node = which("node");
  if (!node) throw new Error("Node.js 24 with bundled npm is required");
  const version = command("node", ["--version"], { capture: true });
  if (!/^v24\./.test(version)) throw new Error(`Node.js 24 is required; active runtime is ${version}`);
  const npm = which(process.platform === "win32" ? "npm.cmd" : "npm");
  if (!npm) throw new Error("npm bundled with Node.js 24 is required");
  return node;
}

export function shouldReuseAzureSession(accountTenant, targetTenant) {
  return typeof accountTenant === "string" &&
    accountTenant.trim().length > 0 &&
    accountTenant.trim().toLowerCase() === targetTenant.trim().toLowerCase();
}

function verifyAzureTenant(targetTenant) {
  let accountTenant = "";
  try {
    accountTenant = command(azExecutable(), ["account", "show", "--query", "tenantId", "--output", "tsv"], { capture: true });
  } catch {
    accountTenant = "";
  }

  if (!process.stdin.isTTY && shouldReuseAzureSession(accountTenant, targetTenant)) {
    try {
      command(azExecutable(), [
        "account", "get-access-token",
        "--tenant", targetTenant,
        "--resource", "https://analysis.windows.net/powerbi/api",
        "--output", "none",
      ], { capture: true });
      return;
    } catch {
      if (!process.stdin.isTTY) {
        throw new Error("Azure token refresh is required; run az login --tenant FABRIC_TENANT_ID");
      }
    }
  } else if (!process.stdin.isTTY) {
    throw new Error(accountTenant
      ? "Azure CLI is signed into a different tenant; sign in to FABRIC_TENANT_ID"
      : "Azure sign-in is required; run az login --tenant FABRIC_TENANT_ID");
  }

  console.log(`\nSign-in 1 of 2: Azure CLI. A browser window will open for tenant ${targetTenant}; complete it there.`);
  command(azExecutable(), ["login", "--tenant", targetTenant, "--output", "none"]);
  accountTenant = command(azExecutable(), ["account", "show", "--query", "tenantId", "--output", "tsv"], { capture: true });
  if (!shouldReuseAzureSession(accountTenant, targetTenant)) {
    throw new Error("Azure CLI is signed into a different tenant; sign in to FABRIC_TENANT_ID");
  }
  command(azExecutable(), [
    "account", "get-access-token",
    "--tenant", targetTenant,
    "--resource", "https://analysis.windows.net/powerbi/api",
    "--output", "none",
  ], { capture: true });
}

function az(method, url, payload) {
  const headers = [
    "x-ms-fabric-skill=spark-cli",
    "Accept=application/json",
  ];
  if (payload) headers.push("Content-Type=application/json");
  const args = [
    "rest",
    "--method", method,
    "--resource", "https://api.fabric.microsoft.com",
    "--headers", ...headers,
    "--url", url,
  ];
  let bodyFile = null;
  try {
    if (payload) {
      bodyFile = path.join(os.tmpdir(), `logpulse-${crypto.randomUUID()}.json`);
      fs.writeFileSync(bodyFile, JSON.stringify(payload), "utf8");
      args.push("--body", `@${bodyFile}`);
    }
    const output = command(azExecutable(), args, { capture: true });
    return output ? JSON.parse(output) : {};
  } finally {
    if (bodyFile && fs.existsSync(bodyFile)) fs.unlinkSync(bodyFile);
  }
}

function paged(url) {
  const result = az("GET", url);
  return result.value || result.items || [];
}

function preflight(lane, savedTargets = null) {
  const targets = savedTargets || collectConfig();
  const node = nodeMajor();
  for (const tool of ["az", "git"]) {
    if (!which(tool)) throw new Error(`${tool} is required`);
  }
  if (["all", "ml", "analytics"].includes(lane)) {
    const python = compatibilityPython();
    try {
      command(python.command, ["-c", "import azure.storage.filedatalake"], { capture: true });
    } catch (error) {
      throw new Error(`OneLake SDK dependency check failed; run preflight with -Install (Windows) or --install (macOS/Linux): ${error.message}`);
    }
  }
  verifyAzureTenant(targets.tenant_id);
  if (!fs.existsSync(path.join(ROOT, "fabric", "staging", "pilot-gold"))) {
    throw new Error("Approved existing pilot package is missing");
  }
  for (const app of lane === "analytics" ? ["apps/predictive-maintenance-dashboard"] : lane === "all" ? ["apps/lp-rayfin-app", "apps/predictive-maintenance-dashboard"] : ["apps/lp-rayfin-app"]) {
    const appPath = path.join(ROOT, app);
    if (!fs.existsSync(path.join(appPath, "package.json"))) throw new Error(`Missing app manifest: ${app}`);
  }
  return { targets, node, lane };
}

function verifyRayfinTenant(node, appRelative, tenant) {
  const app = path.join(ROOT, appRelative);
  const cli = path.join(app, "node_modules", "@microsoft", "rayfin-cli", "scripts", "main");
  if (!fs.existsSync(cli)) throw new Error(`Rayfin dependencies are missing for ${appRelative}; restore with npm ci`);
  let output = command(node, [cli, "--json", "login", "status"], { cwd: app, capture: true });
  let status = parseRayfinStatus(output, appRelative);
  if (status.status !== "ok" ||
      typeof status.tenant !== "string" ||
      status.tenant.toLowerCase() !== tenant.toLowerCase() ||
      (status.configuredTenant != null && status.configuredTenant.toLowerCase() !== tenant.toLowerCase())) {
    if (!process.stdin.isTTY) {
      throw new Error(`Rayfin sign-in is required for ${appRelative}; run the supported Rayfin login in a terminal`);
    }
    command(node, [cli, "login", "--tenant", tenant], { cwd: app });
    output = command(node, [cli, "--json", "login", "status"], { cwd: app, capture: true });
    status = parseRayfinStatus(output, appRelative);
  }
  if (status.status !== "ok") throw new Error(`Rayfin login is not ready for ${appRelative}`);
  if (typeof status.tenant !== "string" || !status.tenant) {
    throw new Error(`Rayfin login status omitted tenant identity for ${appRelative}`);
  }
  if (status.tenant.toLowerCase() !== tenant.toLowerCase()) {
    throw new Error(`Rayfin login tenant mismatch for ${appRelative}`);
  }
  if (status.configuredTenant != null &&
      (!/^[0-9a-f-]+$/i.test(status.configuredTenant) ||
       status.configuredTenant.toLowerCase() !== tenant.toLowerCase())) {
    throw new Error(`Rayfin configuredTenant mismatch for ${appRelative}`);
  }
  return status;
}

export function rayfinAppsForLane(lane) {
  if (lane === "analytics") return ["apps/predictive-maintenance-dashboard"];
  if (lane === "all") return ["apps/lp-rayfin-app", "apps/predictive-maintenance-dashboard"];
  if (lane === "foundation" || lane === "app") return ["apps/lp-rayfin-app"];
  return [];
}

// Sign in to every Rayfin app the lane will use before anything is created,
// so no sign-in prompt can appear mid-run.
function verifyRayfinApps(node, lane, tenant) {
  const apps = rayfinAppsForLane(lane);
  // Interactive runs always sign in fresh so the session cannot lapse mid-run; one login serves every app.
  if (process.stdin.isTTY && apps.length) {
    const app = path.join(ROOT, apps[0]);
    const cli = path.join(app, "node_modules", "@microsoft", "rayfin-cli", "scripts", "main");
    if (!fs.existsSync(cli)) throw new Error(`Rayfin dependencies are missing for ${apps[0]}; restore with npm ci`);
    console.log(`\nSign-in 2 of 2: Rayfin. A browser window will open for tenant ${tenant}; complete it there. One sign-in covers both apps.`);
    command(node, [cli, "login", "--tenant", tenant], { cwd: app });
    console.log("Rayfin sign-in complete.");
  }
  for (const app of apps) {
    const status = verifyRayfinTenant(node, app, tenant);
    const who = [status.user, status.account, status.username].find((value) => typeof value === "string" && value);
    console.log(`Rayfin signed in: ${app} (tenant ${status.tenant}${who ? `, ${who}` : ""})`);
  }
}

async function confirmConfig(targets, assumeYes) {
  const show = (label, value) => console.log(`  ${label}: ${value || "(not set)"}`);
  console.log("Configuration (.env):");
  show("Tenant", targets.tenant_id);
  show("Capacity", targets.capacity?.name);
  const workspace = targets.workspace || targets.app_workspace;
  show("Workspace", workspace?.name);
  show("Lakehouse", targets.lakehouse?.name);
  if (assumeYes || !process.stdin.isTTY) return;
  const answer = await ask("Use these values? [Y/n]: ");
  if (["n", "no"].includes(answer.trim().toLowerCase())) {
    throw new Error("Update .env and rerun; nothing was created");
  }
}

// A registry from another workspace blocks the analytics lane ("belongs to another target").
function archiveStaleDashboardRegistry() {
  const registry = path.join(ROOT, "apps", "predictive-maintenance-dashboard", "rayfin", ".deployments.json");
  if (!fs.existsSync(registry)) return;
  const backup = `${registry}.bak-${Date.now()}`;
  fs.renameSync(registry, backup);
  console.log(`Archived stale dashboard registry to ${path.basename(backup)} for this fresh deployment.`);
}

const DASHBOARD_BINDING_FILES = [
  "apps/lp-rayfin-app/rayfin/rayfin.yml",
  "apps/predictive-maintenance-dashboard/rayfin/rayfin.yml",
  "apps/predictive-maintenance-dashboard/rayfin/connectors/maintenance/schema.ts",
  "apps/predictive-maintenance-dashboard/src/lib/connectors.ts",
];

// A previous run leaves its semantic-model binding in these tracked files; a fresh run needs the shipped placeholders.
// Hide per-deployment connector bindings from git status so they are not committed by accident.
function hideDashboardBinding(hide) {
  spawnSync("git", ["update-index", hide ? "--skip-worktree" : "--no-skip-worktree", "--", ...DASHBOARD_BINDING_FILES],
    { cwd: ROOT, encoding: "utf8" });
}

function restoreDashboardBinding() {
  hideDashboardBinding(false);
  try {
    restoreDashboardBindingFiles();
  } finally {
    hideDashboardBinding(true);
  }
}

function restoreDashboardBindingFiles() {
  const changed = spawnSync("git", ["status", "--porcelain", "--", ...DASHBOARD_BINDING_FILES],
    { cwd: ROOT, encoding: "utf8" });
  if (changed.status !== 0 || !changed.stdout.trim()) return;
  const backup = path.join(ROOT, "fabric", "build", "binding-backups", String(Date.now()));
  fs.mkdirSync(backup, { recursive: true });
  for (const file of DASHBOARD_BINDING_FILES) {
    const source = path.join(ROOT, file);
    if (fs.existsSync(source)) fs.copyFileSync(source, path.join(backup, file.replaceAll("/", "__")));
  }
  const restored = spawnSync("git", ["checkout", "--", ...DASHBOARD_BINDING_FILES], { cwd: ROOT, encoding: "utf8" });
  if (restored.status !== 0) {
    throw new Error(`Could not restore the dashboard connector files from git: ${restored.stderr.trim()}`);
  }
  console.log(`Restored dashboard connector files to the shipped placeholders (backup: ${path.relative(ROOT, backup)}).`);
}

export function parseRayfinStatus(output, appRelative) {
  const jsonText = output.replace(/^\u{1F440} Found Rayfin project root: [^\r\n]*(?:\r?\n)?/u, "");
  let status;
  try {
    status = JSON.parse(jsonText);
  } catch {
    throw new Error(`Rayfin login status returned invalid JSON for ${appRelative}`);
  }
  if (!status || typeof status !== "object" || Array.isArray(status)) {
    throw new Error(`Rayfin login status returned an invalid object for ${appRelative}`);
  }
  return status;
}

function verifyOrCreateResource(target, inventoryUrl, createUrl, payload) {
  if (target.id) {
    const item = az("GET", `${inventoryUrl}/${target.id}`);
    if (target.name && item.displayName && item.displayName !== target.name) {
      throw new Error(`Saved ${target.name || "resource"} identity has changed; no silent adoption`);
    }
    target.id = item.id;
    return target;
  }
  const inventory = paged(inventoryUrl);
  const matches = inventory.filter((item) => item.displayName === target.name);
  if (matches.length > 1) {
    throw new Error(`Multiple resources named ${target.name} exist; no ambiguous adoption`);
  }
  if (matches.length === 1) {
    target.id = matches[0].id;
    return target;
  }
  const created = az("POST", createUrl, payload);
  if (!created.id) throw new Error(`Fabric did not return an ID while creating ${target.name}`);
  target.id = created.id;
  return target;
}

async function prompt(message) {
  if (!process.stdin.isTTY) return false;
  await ask(message);
  return true;
}

async function modeChoice() {
  if (!process.stdin.isTTY) return null;
  const answer = await ask("Credentials verified. Continue as [I]nteractive or switch to [A]utopilot: ");
  const choice = answer.trim().toLowerCase();
  if (["i", "interactive"].includes(choice)) return "interactive";
  if (["a", "autopilot"].includes(choice)) return "autopilot";
  throw new Error("Choose I for Interactive or A for Autopilot");
}

function ensureRun(lane) {
  const stamp = new Date().toISOString().replace(/[-:.TZ]/g, "").slice(0, 15);
  const run = path.join(RUN_ROOT, `${stamp}-${crypto.randomBytes(4).toString("hex")}`);
  fs.mkdirSync(path.join(run, "source", "fabric", "build"), { recursive: true });
  return run;
}

export function writeJson(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const temporary = `${file}.${process.pid}-${crypto.randomUUID()}.tmp`;
  try {
    fs.writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 });
    for (let attempt = 0; ; attempt += 1) {
      try {
        fs.renameSync(temporary, file);
        break;
      } catch (error) {
        if (!["EPERM", "EACCES", "EBUSY"].includes(error.code) || attempt >= 4) throw error;
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 100 * (attempt + 1));
      }
    }
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
}

export function sourceFingerprint(root, entries) {
  const hashes = {};
  const visit = (relative) => {
    const absolute = path.join(root, relative);
    if (!fs.existsSync(absolute)) return;
    if (fs.lstatSync(absolute).isSymbolicLink()) throw new Error(`Deployment sources must not be symlinks: ${relative}`);
    if (fs.statSync(absolute).isDirectory()) {
      for (const name of fs.readdirSync(absolute).sort()) {
        if (["node_modules", "dist", ".git", ".temp", "__pycache__", ".deployments.json"].includes(name) || name.startsWith(".env") || name.endsWith(".tsbuildinfo")) continue;
        visit(path.join(relative, name));
      }
    } else {
      hashes[relative.split(path.sep).join("/")] = sha256(absolute);
    }
  };
  for (const relative of entries) visit(relative);
  return crypto.createHash("sha256").update(JSON.stringify(hashes)).digest("hex");
}

export async function checkpointPublication(run, state, name, inputs, publish, verify, retry = false) {
  state.checkpoints ||= {};
  if (typeof state.checkpoints !== "object" || Array.isArray(state.checkpoints)) {
    throw new Error("Malformed publication checkpoints; inspect run.json before resuming");
  }
  const currentInputs = () => crypto.createHash("sha256").update(JSON.stringify(inputs())).digest("hex");
  const before = currentInputs();
  const saved = state.checkpoints[name];
  if (saved && (!["running", "complete"].includes(saved.status) ||
      typeof saved.inputs_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(saved.inputs_sha256))) {
    throw new Error(`Malformed ${name} checkpoint; inspect run.json before resuming`);
  }
  if (saved?.status === "running" && !retry && (!saved.result || saved.inputs_sha256 !== before)) {
    throw new Error(`${name} publication was interrupted; inspect Rayfin up status, then explicitly resume with --retry-publication if needed`);
  }
  if (saved?.status === "complete" || (saved?.status === "running" && saved.result && !retry)) {
    await verify(saved.result);
    if (saved.inputs_sha256 === before) {
      state.checkpoints[name] = { ...saved, status: "complete",
        completed_at: saved.completed_at || new Date().toISOString(), verified_at: new Date().toISOString() };
      writeJson(path.join(run, "run.json"), state);
      console.log(`Checkpoint verified: ${name}; skipping publication.`);
      return saved.result;
    }
  }
  const startedAt = new Date().toISOString();
  state.checkpoints[name] = { status: "running", inputs_sha256: before, started_at: startedAt };
  writeJson(path.join(run, "run.json"), state);
  const result = await publish();
  if (saved?.result && (saved.result.id !== result.id || saved.result.workspace_id !== result.workspace_id)) {
    throw new Error(`${name} publication changed its saved resource identity; inspect before resuming`);
  }
  state.checkpoints[name] = { ...state.checkpoints[name], result, inputs_sha256: currentInputs() };
  writeJson(path.join(run, "run.json"), state);
  await verify(result);
  state.checkpoints[name] = {
    status: "complete", inputs_sha256: currentInputs(), result,
    started_at: startedAt, completed_at: new Date().toISOString(),
  };
  writeJson(path.join(run, "run.json"), state);
  return result;
}

export function assertTargetCompatibility(saved, actual) {
  if (saved.tenant_id && actual.tenant_id && saved.tenant_id.toLowerCase() !== actual.tenant_id.toLowerCase()) {
    throw new Error("Configured tenant conflicts with the saved run; no target files changed");
  }
  for (const section of ["capacity", "workspace", "app_workspace", "ml_workspace", "lakehouse"]) {
    for (const field of ["id", "name"]) {
      const expected = saved[section]?.[field];
      const current = actual[section]?.[field];
      if (expected && current && (field === "id" ? expected.toLowerCase() !== current.toLowerCase() : expected !== current)) {
        throw new Error(`Configured ${section}.${field} conflicts with the saved run; no target files changed`);
      }
      for (const [key, item] of Object.entries(saved.items || {})) {
        if (item?.id && actual.items?.[key]?.id && item.id.toLowerCase() !== actual.items[key].id.toLowerCase()) {
          throw new Error(`Saved ${key} identity conflicts with target state; no target files changed`);
        }
      }
    }
  }
}

function saveRunTargets(run, state) {
  const shared = path.join(ROOT, "fabric", "config", "targets.local.json");
  if (fs.existsSync(shared)) assertTargetCompatibility(state.targets, JSON.parse(fs.readFileSync(shared, "utf8")));
  writeJson(path.join(run, "targets.json"), state.targets);
  writeJson(shared, state.targets);
  writeJson(path.join(run, "run.json"), state);
}

export function restoreRunTargets(run, state) {
  const file = path.join(run, "targets.json");
  if (fs.existsSync(file)) {
    const targets = JSON.parse(fs.readFileSync(file, "utf8"));
    assertTargetCompatibility(state.targets, targets);
    state.targets = targets;
  }
}

function syncRunTargets(run, state) {
  restoreRunTargets(run, state);
  saveRunTargets(run, state);
}

export function helperArguments(run, script, args) {
  return [
    ...args, "--targets", path.join(run, "targets.json"),
    "--checkpoint", path.join(run, "checkpoints", `${path.basename(script, ".py")}.json`),
  ];
}

export function notebookInputsFingerprint(artifacts, source) {
  const hashes = Object.keys(artifacts.files || {}).sort()
    .map((name) => {
      const item = artifacts.files[name];
      if (!item.readback_verified || !/^[0-9a-f]{64}$/.test(item.sha256 || "")) {
        throw new Error(`Missing verified artifact fingerprint for ${name}; refusing notebook execution`);
      }
      return [name, item.sha256];
    });
  if (artifacts.state !== "verified" || source.state !== "verified" || !hashes.length ||
      !/^[0-9a-f]{64}$/.test(source.config?.sha256 || "") || !source.app_source?.sql_database?.id) {
    throw new Error("Missing verified ML/config/source evidence; refusing notebook execution");
  }
  return crypto.createHash("sha256").update(JSON.stringify({
    artifacts: hashes, config_sha256: source.config.sha256, sql_database_id: source.app_source.sql_database.id,
  })).digest("hex");
}

function timing(run, name, kind, seconds, status = "complete") {
  const file = path.join(run, "source", "fabric", "build", "deployment-timings.json");
  const state = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, "utf8")) : { attempts: [] };
  const budget = PHASE_BUDGET_SECONDS[name];
  const overBudget = status === "complete" && budget && seconds > budget;
  if (overBudget) {
    console.warn(`BUDGET EXCEEDED: ${name} took ${Math.round(seconds)}s (budget ${budget}s)`);
  }
  state.attempts.push({ phase: name, seconds, status: overBudget ? "over-budget" : status, budget_seconds: budget || null, kind, recorded_at: new Date().toISOString() });
  writeJson(file, state);
}

function printTimingSummary(run) {
  const file = path.join(run, "source", "fabric", "build", "deployment-timings.json");
  if (!fs.existsSync(file)) return;
  const attempts = JSON.parse(fs.readFileSync(file, "utf8")).attempts;
  const fmt = (s) => `${s.toFixed(1)}s (${Math.floor(s / 60)}m ${Math.round(s % 60)}s)`;
  console.log("\nPer-phase timings (parallel phases overlap):");
  const phases = attempts.filter((x) => x.kind !== "wall");
  for (const a of phases) {
    const over = a.status === "over-budget" && a.budget_seconds ? ` (+${Math.round(a.seconds - a.budget_seconds)}s over ${a.budget_seconds}s budget)` : "";
    console.log(`  ${a.phase.padEnd(46)} ${fmt(a.seconds).padStart(18)}  ${a.status}${over}`);
  }
  const wall = attempts.filter((x) => x.kind === "wall").at(-1);
  if (wall) console.log(`  ${"TOTAL (invocation elapsed)".padEnd(46)} ${fmt(wall.seconds).padStart(18)}`);
  for (const a of phases.filter((x) => x.status === "over-budget")) {
    const longest = phases.filter((x) => x !== a && x.status !== "pending").sort((x, y) => y.seconds - x.seconds)[0];
    if (longest) console.log(`Over budget: "${a.phase}" includes parallel work; longest single phase was "${longest.phase}" (${Math.round(longest.seconds)}s).`);
  }
}

// Final report: one run-scoped summary with the app URLs, since fabric/build/deployment-summary.md accumulates every run.
function printRunReport(run, state, started) {
  const targets = state.targets || {};
  const workspaceId = (targets.workspace || targets.app_workspace || {}).id;
  const lines = [`Run: ${path.basename(run)}`, `Elapsed: ${Math.floor((performance.now() - started) / 60000)}m ${Math.round(((performance.now() - started) / 1000) % 60)}s`];
  const uploaderId = state.checkpoints?.uploader?.result?.id;
  const registryFile = path.join(ROOT, "apps", "lp-rayfin-app", "rayfin", ".deployments.json");
  if (uploaderId && fs.existsSync(registryFile)) {
    const registry = JSON.parse(fs.readFileSync(registryFile, "utf8"));
    const entry = Object.values(registry.deployments || {}).find((item) => item.fabricItemId === uploaderId);
    if (entry?.hostingUrl) lines.push(`Uploader app URL: ${entry.hostingUrl}`);
  }
  const dashboard = targets.items?.dashboard_app?.hosting_url;
  if (dashboard) lines.push(`Dashboard URL: ${dashboard}`);
  if (workspaceId) lines.push(`Workspace: https://app.fabric.microsoft.com/groups/${workspaceId}/list`);
  if (workspaceId && targets.lakehouse?.id) lines.push(`Lakehouse: https://app.fabric.microsoft.com/groups/${workspaceId}/lakehouses/${targets.lakehouse.id}`);
  console.log(`\n${lines.join("\n")}`);
  fs.writeFileSync(path.join(run, "summary.md"), `# LogPulse deployment\n\n${lines.map((line) => `- ${line}`).join("\n")}\n`, "utf8");
}

// Fabric data, items and processing share one budget; each Rayfin app has its own.
const PHASE_BUDGET_SECONDS = {
  "Uploader App publication": 300,
  "Analytics lane": 300,
  "Analytics compatibility lane": 300,
  "Early model and dashboard publish": 300,
  "Data, items and processing": 600,
};
// Hard stop for a hung child process: twice the budget, so slow runs finish but hangs fail with a resume command.
const CHILD_TIMEOUT_MS = { publish: 600_000, analytics: 600_000, upload: 1_200_000, preload: 1_200_000, notebooks: 1_800_000 };

function timeoutError(what, ms) {
  return new Error(`${what} timed out after ${Math.round(ms / 1000)}s (hung child process stopped)`);
}

function measurePromise(run, name, kind, promise) {
  const started = performance.now();
  return promise.then(
    (value) => {
      timing(run, name, kind, (performance.now() - started) / 1000, "complete");
      return value;
    },
    (error) => {
      timing(run, name, kind, (performance.now() - started) / 1000, "failed");
      throw error;
    },
  );
}

export function compatibilityPython() {
  const venvCandidates = process.platform === "win32"
    ? [path.join(ROOT, ".venv", "Scripts", "python.exe")]
    : [path.join(ROOT, ".venv", "bin", "python")];
  for (const candidate of venvCandidates) {
    if (fs.existsSync(candidate)) {
      const result = spawnSync(candidate, ["-c",
        "import sys; raise SystemExit(0 if (3,12)<=sys.version_info[:2]<(3,15) else 1)"],
      { encoding: "utf8" });
      if (result.status === 0) return { command: candidate, prefix: [] };
    }
  }
  throw new Error("Project .venv (Python 3.12-3.14) is missing; run: sh scripts/preflight.sh --install");
}

function runCompatibilityHelper(run, script, args, timeoutMs = CHILD_TIMEOUT_MS.upload) {
  const python = compatibilityPython();
  const evidence = path.join(run, `${path.basename(script, ".py")}-${Date.now()}.json`);
  const result = spawnSync(python.command,
    [...python.prefix, path.join(ROOT, "fabric", "tools", script), ...helperArguments(run, script, args), "--output", evidence],
    { cwd: ROOT, stdio: "inherit", timeout: timeoutMs });
  if (result.error?.code === "ETIMEDOUT") throw timeoutError(script, timeoutMs);
  if (result.error) throw result.error;
  if (result.status !== 0) {
    const failure = new Error(`${script} compatibility helper exited ${result.status}`);
    failure.exitCode = result.status;
    throw failure;
  }
  return evidence;
}

function runHelperStatus(run, script, args, timeoutMs = CHILD_TIMEOUT_MS.analytics) {
  const python = compatibilityPython();
  const evidence = path.join(run, `${path.basename(script, ".py")}-${Date.now()}.json`);
  const result = spawnSync(python.command,
    [...python.prefix, path.join(ROOT, "fabric", "tools", script), ...helperArguments(run, script, args), "--output", evidence],
    { cwd: ROOT, stdio: "inherit", timeout: timeoutMs });
  if (result.error?.code === "ETIMEDOUT") throw timeoutError(script, timeoutMs);
  if (result.error) throw result.error;
  return { status: result.status, evidence };
}

function persistMlAppSource(run, state, evidencePath) {
  if (!fs.existsSync(evidencePath)) return;
  const evidence = JSON.parse(fs.readFileSync(evidencePath, "utf8"));
  const sql = evidence.app_source && evidence.app_source.sql_database;
  if (!sql || !sql.id || !sql.displayName) return;
  state.targets.items = state.targets.items || {};
  state.targets.items.sql_database = {
    id: sql.id,
    displayName: sql.displayName,
    type: sql.type || "SQLDatabase",
  };
  saveRunTargets(run, state);
}

function commandAsync(commandName, args, options = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(commandName, args, {
      cwd: options.cwd || ROOT,
      stdio: "inherit",
      shell: false,
      windowsHide: false,
      timeout: options.timeout,
    });
    child.on("error", reject);
    child.on("exit", (code, signal) => {
      if (code === 0) resolve();
      else if (options.timeout && signal) reject(timeoutError(commandName, options.timeout));
      else reject(new Error(`${commandName} exited ${code ?? "from signal"}${signal ? ` (${signal})` : ""}`));
    });
  });
}

function runCompatibilityHelperAsync(run, script, args, timeoutMs = CHILD_TIMEOUT_MS.upload) {
  const python = compatibilityPython();
  const evidence = path.join(run, `${path.basename(script, ".py")}-${Date.now()}.json`);
  return new Promise((resolve, reject) => {
    const child = spawn(python.command,
      [...python.prefix, path.join(ROOT, "fabric", "tools", script), ...helperArguments(run, script, args), "--output", evidence],
      { cwd: ROOT, stdio: "inherit", shell: false, windowsHide: false, timeout: timeoutMs });
    child.on("error", reject);
    child.on("exit", (code, signal) => {
      if (code === 0) resolve(evidence);
      else if (signal) reject(timeoutError(script, timeoutMs));
      else reject(new Error(`${script} compatibility helper exited ${code}`));
    });
  });
}

async function main() {
  const argv = process.argv.slice(2);
  const laneArg = argv.find((_, index) => argv[index - 1] === "--lane");
  const lane = laneArg || "all";
  const resumeArg = argv.find((_, index) => argv[index - 1] === "--resume");
  const modeArg = argv.find((_, index) => argv[index - 1] === "--mode");
  const preflightOnly = argv.includes("--preflight");
  let retryPublication = argv.includes("--retry-publication");
  if (!LANES.has(lane)) fail(`Invalid lane ${lane}`);
  if (argv.includes("--help") || argv.includes("-h")) {
    console.log("Usage: node scripts/deploy.mjs [--lane all|foundation|app|ml|analytics] [--resume RUN_ID] [--mode I|A|Interactive|Autopilot] [--notebooks-done] [--retry-failed-notebooks] [--retry-publication] [--preflight] [--yes] [--tenant GUID] [--capacity NAME] [--workspace NAME] [--lakehouse NAME]");
    console.log("--tenant/--capacity/--workspace/--lakehouse replace the .env prompts (needed without a TTY); a changed workspace archives saved targets.");
    console.log("Lane all preloads SITE-01 logs, runs notebooks 00-03, frames the semantic model and publishes the dashboard.");
    return;
  }

  const started = performance.now();
  let run;
  let state;
  let prepared;
  if (resumeArg) {
    if (path.basename(resumeArg) !== resumeArg || resumeArg === "." || resumeArg === "..") {
      fail("Resume requires a run ID, not a path");
    }
    run = path.join(RUN_ROOT, resumeArg);
    const statePath = path.join(run, "run.json");
    if (!fs.existsSync(statePath)) fail(`Saved run does not exist: ${resumeArg}`);
    state = JSON.parse(fs.readFileSync(statePath, "utf8"));
    restoreRunTargets(run, state);
    assertTargetCompatibility(state.targets, collectConfig());
    if (!preflightOnly && lane === "all" && state.checkpoint_version !== 1) {
      throw new Error(`This legacy run has no stage/job checkpoints; refusing to replay lane all. If notebooks succeeded, resume with: node scripts/deploy.mjs --lane analytics --resume ${resumeArg} --notebooks-done. Otherwise choose only the unfinished narrow lane`);
    }
    state.lane = lane;
    prepared = preflight(lane, state.targets);
  } else {
    const flag = (name) => argv.find((_, index) => argv[index - 1] === name);
    const envStep = preflightOnly ? { prompted: false, workspaceChanged: false } : await ensureEnv(argv.includes("--yes"), {
      FABRIC_TENANT_ID: flag("--tenant"),
      FABRIC_CAPACITY_NAME: flag("--capacity"),
      FABRIC_WORKSPACE_NAME: flag("--workspace"),
      ML_LAKEHOUSE_NAME: flag("--lakehouse"),
    });
    const workspaceChanged = !preflightOnly && (envStep.workspaceChanged || savedTargetsNameOtherWorkspace());
    if (workspaceChanged) archiveSavedTargets();
    prepared = preflight(lane);
    verifyRayfinApps(prepared.node, lane, prepared.targets.tenant_id);
    if (preflightOnly) {
      console.log("Native preflight passed. No Fabric resources or run evidence were created.");
      return;
    }
    await confirmConfig(prepared.targets, argv.includes("--yes") || envStep.prompted);
    if (lane === "all" && (workspaceChanged || !fs.existsSync(path.join(ROOT, "fabric", "config", "targets.local.json")))) {
      archiveStaleDashboardRegistry();
      restoreDashboardBinding();
    }
    run = ensureRun(lane);
    state = { lane, phase: "prepared", intent: null, checkpoint_version: 1, checkpoints: {}, targets: prepared.targets };
  }
  if (preflightOnly) {
    verifyRayfinApps(prepared.node, lane, state.targets.tenant_id);
    console.log("Native preflight passed. No Fabric resources or state changes were created.");
    return;
  }
  const statePath = path.join(run, "run.json");
  saveRunTargets(run, state);
  const resumeCommand = `node scripts/deploy.mjs --lane ${lane} --resume ${path.basename(run)}`;
  console.log(`Run: ${path.basename(run)}`);
  console.log(`Resume: ${resumeCommand}${lane === "analytics" ? " --notebooks-done" : ""}`);
  activeResumeCommand = `${resumeCommand}${lane === "analytics" ? " --notebooks-done" : ""}`;

  if (resumeArg) verifyRayfinApps(prepared.node, lane, prepared.targets.tenant_id);

  if (lane === "foundation" || lane === "all" || lane === "app") {
    const capacityUrl = "https://api.fabric.microsoft.com/v1/capacities";
    const capacities = paged(capacityUrl).filter((item) =>
      (!state.targets.capacity.id || item.id === state.targets.capacity.id) &&
      (!state.targets.capacity.name || item.displayName === state.targets.capacity.name));
    if (capacities.length !== 1 || capacities[0].state !== "Active") {
      fail("Selected existing capacity is not uniquely available and Active");
    }
    state.targets.capacity.id = capacities[0].id;
    state.targets.capacity.name = capacities[0].displayName;
    saveRunTargets(run, state);
  }

  if (!resumeArg) {
    let selectedMode = null;
    if (modeArg) {
      const normalized = modeArg.trim().toLowerCase();
      if (["i", "interactive"].includes(normalized)) selectedMode = "interactive";
      else if (["a", "autopilot"].includes(normalized)) selectedMode = "autopilot";
      else fail("Choose I for Interactive or A for Autopilot");
    } else {
      selectedMode = await modeChoice();
    }
    if (!selectedMode) {
      timing(run, "Sign-in to Autopilot handoff", "manual", (performance.now() - started) / 1000, "pending");
      console.log(`Run prepared: ${run}`);
      console.log(`Resume: node scripts/deploy.mjs --lane ${lane} --resume ${path.basename(run)}`);
      process.exit(2);
    }
    if (selectedMode === "autopilot" && !modeArg) {
      console.log("Switch Copilot CLI to Autopilot, then press Enter in the deployment terminal.");
    }
  }

  if (lane === "foundation" || lane === "all" || lane === "app") {
    const resourceStarted = performance.now();
    const capacityId = state.targets.capacity.id;
    state.targets.workspace = verifyOrCreateResource(
      state.targets.workspace || state.targets.app_workspace,
      "https://api.fabric.microsoft.com/v1/workspaces",
      "https://api.fabric.microsoft.com/v1/workspaces",
      { displayName: (state.targets.workspace || state.targets.app_workspace).name, capacityId },
    );
    saveRunTargets(run, state);
    const workspaceReadback = az("GET", `https://api.fabric.microsoft.com/v1/workspaces/${state.targets.workspace.id}`);
    if (workspaceReadback.capacityId && workspaceReadback.capacityId !== capacityId) {
      fail("Existing workspace is assigned to a different Fabric capacity");
    }
    if (!workspaceReadback.capacityId) {
      fail("Existing workspace is not assigned to the selected active Fabric capacity");
    }
    state.targets.app_workspace = { ...state.targets.workspace };
    state.targets.ml_workspace = { ...state.targets.workspace };
    const lakehouseUrl = `https://api.fabric.microsoft.com/v1/workspaces/${state.targets.workspace.id}/lakehouses`;
    state.targets.lakehouse = verifyOrCreateResource(
      state.targets.lakehouse,
      lakehouseUrl,
      lakehouseUrl,
      { displayName: state.targets.lakehouse.name, creationPayload: { enableSchemas: true } },
    );
    timing(run, "Workspace and Lakehouse provisioning", "active",
      (performance.now() - resourceStarted) / 1000);
    state.checkpoints ||= {};
    state.checkpoints.foundation = {
      status: "complete", completed_at: new Date().toISOString(),
      inputs_sha256: crypto.createHash("sha256").update(JSON.stringify({
        tenant_id: state.targets.tenant_id, capacity_id: capacityId,
        workspace: state.targets.workspace, lakehouse: state.targets.lakehouse,
      })).digest("hex"),
      result: { workspace_id: state.targets.workspace.id, lakehouse_id: state.targets.lakehouse.id,
        capacity_id: capacityId },
    };
    saveRunTargets(run, state);
  }
  if (lane === "ml" && (!(state.targets.workspace || state.targets.ml_workspace).id || !state.targets.lakehouse.id)) {
    fail("ML lane requires an existing resumable run with resolved ML workspace and Lakehouse IDs");
  }

  const publishUploader = async () => {
    const app = path.join(ROOT, "apps", "lp-rayfin-app");
    const cli = path.join(app, "node_modules", "@microsoft", "rayfin-cli", "scripts", "main");
    if (!fs.existsSync(cli)) fail("Uploader dependencies are missing; restore with npm ci");
    const appStarted = performance.now();
    const identity = () => {
      const registry = JSON.parse(fs.readFileSync(path.join(app, "rayfin", ".deployments.json"), "utf8"));
      const active = registry.deployments?.[registry.active];
      if (!active?.fabricItemId || active.fabricWorkspaceId !== state.targets.app_workspace.id) {
        throw new Error("Uploader deployment registry does not confirm the configured workspace/item");
      }
      return { id: active.fabricItemId, workspace_id: active.fabricWorkspaceId };
    };
    const result = await checkpointPublication(run, state, "uploader",
      () => ({ source_sha256: sourceFingerprint(app, ["."]),
        workspace_id: state.targets.app_workspace.id, tenant_id: state.targets.tenant_id }),
      async () => {
        await commandAsync(prepared.node, [cli, "up", "--json", "--workspace-id", state.targets.app_workspace.id,
          "--tenant", state.targets.tenant_id], { cwd: app, timeout: CHILD_TIMEOUT_MS.publish });
        return identity();
      },
      async (saved) => {
        if (JSON.stringify(identity()) !== JSON.stringify(saved)) throw new Error("Uploader registry identity changed; refusing silent adoption");
        const status = parseRayfinStatus(command(prepared.node, [cli, "up", "status", "--json"],
          { cwd: app, capture: true }), "apps/lp-rayfin-app");
        if (status.item?.id !== saved.id || status.workspace?.id !== saved.workspace_id ||
            status.endpointHealth?.httpStatus !== 200 || !status.endpointHealth?.authenticated) {
          throw new Error("Uploader checkpoint identity/health verification failed; no automatic republication");
        }
      }, retryPublication);
    timing(run, "Uploader App publication", "active", (performance.now() - appStarted) / 1000);
    return result;
  };

  const deployAnalytics = () => {
    const args = ["--deploy", ...(retryPublication ? ["--retry-publication"] : [])];
    let result = runHelperStatus(run, "deploy_analytics.py", args);
    syncRunTargets(run, state);
    if (result.status === 2 && JSON.parse(fs.readFileSync(result.evidence, "utf8")).pending_stage === "framing") {
      console.log("Resuming the one-time Direct Lake framing refresh.");
      // The model predates the notebook tables, so Fabric can take a few minutes to expose them; poll cheaply.
      const FRAMING_TABLES_NOT_READY = 3;
      const maxAttempts = 30;
      const waitStarted = performance.now();
      for (let attempt = 1; ; attempt += 1) {
        try {
          runCompatibilityHelper(run, "frame_model.py", []);
          break;
        } catch (error) {
          const waiting = error.exitCode === FRAMING_TABLES_NOT_READY;
          if (attempt >= maxAttempts) {
            throw waiting
              ? new Error(`Lakehouse tables still not visible to the semantic model after ${Math.round((performance.now() - waitStarted) / 1000)}s; confirm notebooks 02-03 wrote the prediction tables, then resume: node scripts/deploy.mjs --lane all --resume ${path.basename(run)}`)
              : error;
          }
          if (attempt === 1 || attempt % 6 === 0) {
            console.warn(waiting
              ? `Waiting for Lakehouse tables to become visible to the semantic model (attempt ${attempt}/${maxAttempts}, ${Math.round((performance.now() - waitStarted) / 1000)}s elapsed); retrying every 10 s.`
              : `Framing attempt ${attempt} failed (${error.message}); retrying every 10 s.`);
          }
          Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10_000);
          const framingCheckpoint = path.join(run, "checkpoints", "frame_model.json");
          if (fs.existsSync(framingCheckpoint)) fs.renameSync(framingCheckpoint, `${framingCheckpoint}.failed-${Date.now()}`);
        }
      }
      result = runHelperStatus(run, "deploy_analytics.py", args);
      syncRunTargets(run, state);
    }
    if (result.status !== 0) throw new Error(`deploy_analytics.py exited ${result.status}; inspect ${result.evidence}`);
    return result.evidence;
  };

  if (lane === "app") await publishUploader();

  if (lane === "ml") {
    const mlStarted = performance.now();
    const evidence = await runCompatibilityHelperAsync(run, "deploy_ml_artifacts.py", ["--upload", "--workers", "10"]);
    persistMlAppSource(run, state, evidence);
    timing(run, "ML artifact upload and notebook publication", "active", (performance.now() - mlStarted) / 1000);
    state.phase = "manual";
    writeJson(statePath, state);
    console.log(`Compatibility ML evidence: ${evidence}`);
    console.log("Manual notebook checkpoint: complete the README steps; no notebooks were executed.");
  }

  if (lane === "all" && state.notebooksDone) {
    console.log("Notebooks already completed in this run; skipping to the analytics lane.");
    const evidence = deployAnalytics();
    state.phase = "complete";
    writeJson(statePath, state);
    timing(run, "Invocation elapsed", "wall", (performance.now() - started) / 1000);
    printTimingSummary(run);
    printRunReport(run, state, started);
    console.log(`Compatibility analytics evidence: ${evidence}`);
    console.log(`Run evidence: ${run}`);
    console.log("Phase: complete");
    return;
  }

  if (lane === "all") {
    console.log("Starting Rayfin App publish and ML artifact upload in parallel.");
    const dataStarted = performance.now();
    const results = await Promise.allSettled([
      publishUploader(),
      measurePromise(run, "ML artifact upload and notebook publication", "active",
        runCompatibilityHelperAsync(run, "deploy_ml_artifacts.py", ["--upload", "--workers", "10", "--stage", "artifacts"])),
    ]);
    for (const result of results) if (result.status === "rejected") throw result.reason;

    const configEvidence = await runCompatibilityHelperAsync(run, "deploy_ml_artifacts.py",
      ["--upload", "--stage", "config"]);
    persistMlAppSource(run, state, configEvidence);
    const notebookBase = ["--inputs-fingerprint", notebookInputsFingerprint(
      JSON.parse(fs.readFileSync(results[1].value, "utf8")),
      JSON.parse(fs.readFileSync(configEvidence, "utf8")),
    )];
    if (argv.includes("--retry-failed-notebooks")) notebookBase.push("--retry-failed");

    // Notebooks 00/01 need only the config; the SQL preload and mirror shortcuts are needed from 02 on.
    // The model and dashboard need neither, so all three tracks run together.
    console.log("Running notebooks 00-01 while preloading SITE-01 logs and publishing the model and dashboard.");
    const notebooksStarted = performance.now();
    const earlyStarted = performance.now();
    const earlyPromise = runCompatibilityHelperAsync(run, "deploy_analytics.py", ["--deploy", "--early"], CHILD_TIMEOUT_MS.publish)
      .then(() => "passed", (error) => error);
    const dataTrack = (async () => {
      const preloadStarted = performance.now();
      await runCompatibilityHelperAsync(run, "preload_logs.py", ["--sites", "SITE-01"], CHILD_TIMEOUT_MS.preload);
      timing(run, "SQL data preload", "active", (performance.now() - preloadStarted) / 1000);
      return runCompatibilityHelperAsync(run, "deploy_ml_artifacts.py",
        ["--upload", "--stage", "source", "--wait-for-mirror", "600"]);
    })();
    const trainTrack = runCompatibilityHelperAsync(run, "run_notebooks.py",
      [...notebookBase, "--only", "00_load_pilot", "01_train_evaluate"], CHILD_TIMEOUT_MS.notebooks);
    const tracks = await Promise.allSettled([dataTrack, trainTrack]);
    for (const track of tracks) if (track.status === "rejected") throw track.reason;
    console.log(`Compatibility ML evidence: ${tracks[0].value}`);

    console.log("Running notebooks 02-03 (ingest, score).");
    await runCompatibilityHelperAsync(run, "run_notebooks.py",
      [...notebookBase, "--only", "02_operational_ingestion", "03_score_operational"], CHILD_TIMEOUT_MS.notebooks);

    const earlyResult = await earlyPromise;
    timing(run, "Early model and dashboard publish", "active", (performance.now() - earlyStarted) / 1000,
      earlyResult === "passed" ? "passed" : "failed");
    syncRunTargets(run, state);
    if (earlyResult !== "passed") {
      console.warn(`Early dashboard publish failed (${earlyResult.message}); the analytics lane will retry it.`);
      retryPublication = true;
    }
    state.notebooksDone = true;
    writeJson(statePath, state);
    timing(run, "Notebook execution 00-03", "active", (performance.now() - notebooksStarted) / 1000);
    timing(run, "Data, items and processing", "active", (performance.now() - dataStarted) / 1000);

    const analyticsStarted = performance.now();
    const analyticsEvidence = deployAnalytics();
    timing(run, "Analytics lane", "active", (performance.now() - analyticsStarted) / 1000);
    console.log(`Compatibility analytics evidence: ${analyticsEvidence}`);
    state.phase = "complete";
    writeJson(statePath, state);
    timing(run, "Invocation elapsed", "wall", (performance.now() - started) / 1000);
    printTimingSummary(run);
    printRunReport(run, state, started);
    console.log(`Run evidence: ${run}`);
    console.log("Phase: complete");
    return;
  }
  if (lane === "analytics") {
    const analyticsStarted = performance.now();
    if (!argv.includes("--notebooks-done") && !await prompt("Complete manual notebook steps, then press Enter to continue analytics: ")) {
      timing(run, "Manual notebook checkpoint", "manual", (performance.now() - started) / 1000, "pending");
      console.log(`Resume analytics with: node scripts/deploy.mjs --lane analytics --resume ${path.basename(run)}`);
      process.exit(2);
    }
    const evidence = deployAnalytics();
    timing(run, "Analytics compatibility lane", "active", (performance.now() - analyticsStarted) / 1000);
    state.phase = "complete";
    writeJson(statePath, state);
    console.log(`Compatibility analytics evidence: ${evidence}`);
  }

  timing(run, "Invocation elapsed", "wall", (performance.now() - started) / 1000);
    printTimingSummary(run);
  console.log(`Run evidence: ${run}`);
  console.log(`Phase: ${state.phase}`);
}

const isEntrypoint = process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isEntrypoint) {
  main().catch((error) => fail(error.message));
}
