---
name: deploy-logpulse-fabric
description: Deploy the LogPulse predictive-maintenance demo to Microsoft Fabric by running the repo's deploy scripts. Creates/reuses workspaces and a Lakehouse, uploads the existing pilot data, runtime wheel and notebooks, publishes the Rayfin uploader app and, when ready, the semantic model and dashboard. Use for "deploy LogPulse to Fabric", "set up the predictive maintenance demo", "resume LogPulse deployment".
---

# Deploy LogPulse to Fabric

Treat this like an ARM/Bicep deployment: a deploy request authorizes the routine
steps (preflight, create/reuse, upload, publish). Ask only for missing inputs or
a real conflict. Run commands from the repository root.

## Hard rules
- Never generate data. `--lane all` is fully automated: it preloads SITE-01 logs (`data/rawlogs/SITE-01`, devices XR-CHEST-0001/0008) into the Fabric SQL DB, runs notebooks 00-03 via the Fabric Jobs API (00-01 run while the SQL preload and the early semantic model and dashboard publish proceed in parallel), frames the semantic model (one-time Direct Lake refresh, polled until the tables are visible), then verifies the dashboard. This is authorized by choosing lane all; no manual steps after sign-in. Duration depends on the host and Fabric capacity; do not promise a 20-minute run.
- Never ask for or store passwords/tokens; sign-in is interactive (`az login`, Rayfin login) in the terminal.
- `FABRIC_TENANT_ID` is mandatory; never infer it. In an interactive terminal the deploy script prompts for the four values (current `.env` values are the defaults); in an agent shell they arrive as flags after the CLI prompt. Either way it creates or updates `.env` and archives saved targets if the workspace name changed; otherwise never overwrite `fabric/config/targets.local.json`, and on conflicting values stop and report.
- ML lane only uploads and binds the Lakehouse. Rayfin lanes may rebuild/publish via the Rayfin CLI.
- Default to `--lane all --mode Autopilot`. Standalone `--lane analytics` still gates on the notebooks (use `--notebooks-done`).
- Run all commands yourself in this session's shell, including `az login` and preflight; the user only completes browser sign-in prompts. Never open pop-up terminals or separate windows (no `Start-Process`, `cmd /c start`); the agent shell has no TTY, so the values come from the CLI prompt (step 1b) and are passed as flags.

## Order of tools
1. This skill: follow its steps and guardrails first.
2. Repo scripts (`scripts/deploy.*`, `fabric/tools/*`), which call the Fabric/Power BI/Rayfin APIs, for all deployment actions.
3. Ad-hoc Python only when neither the skill nor the scripts can do the task; helpers always run from the project `.venv` (created by `preflight.sh --install`), never system Python.

## Prerequisites
Run from a clone of the full repo (the skill calls its scripts). Needs a shell with Node 24 (with npm), Python 3.12-3.14, Azure CLI, Git, and an existing active Fabric capacity.

## Steps
1. **Sign-ins first (browser), before anything is created or any value is asked.** Read the existing `.env` and saved targets and run evidence, and ask only whether this is a fresh deployment or a resume if that is unclear. Then, in this session's shell and with the user completing the browser prompts: `az login --tenant <FABRIC_TENANT_ID>`, then one Rayfin login (`node node_modules/@microsoft/rayfin-cli/scripts/main login --tenant <FABRIC_TENANT_ID>` from `apps/lp-rayfin-app`, started so its output is visible; both Rayfin apps share the session), then `.\scripts\deploy.ps1 -Preflight` / `sh scripts/deploy.sh --preflight`, which must print `Rayfin signed in:` for both apps before anything is created. Always sign in fresh; never check session expiry. Never request or accept passwords/tokens in chat.
1b. **Config prompt (in this CLI, every time).** After sign-ins, ask the user in the CLI prompt (ask_user form, one message) for the four values with the current `.env` values as defaults: `FABRIC_TENANT_ID` (GUID; never infer it), `FABRIC_CAPACITY_NAME` (existing active capacity), `FABRIC_WORKSPACE_NAME` (new or existing; call it out, since a changed name archives saved targets and starts a new workspace), `ML_LAKEHOUSE_NAME`. Never skip this prompt, even when `.env` is complete, and never overwrite a nonempty value the user did not change. Pass the answers to the deploy command as flags (`-Tenant -Capacity -Workspace -Lakehouse` / `--tenant --capacity --workspace --lakehouse`); the script writes `.env` and archives `fabric/config/targets.local.json` if the workspace changed. Do not set workspace/Lakehouse IDs for a fresh run. `.env` is gitignored; never commit it. The scripts save resolved IDs and links to the ignored `fabric/config/targets.local.json`.
2. **Prepare locally (first time).** `sh scripts/preflight.sh --install` (Windows: `.\scripts\preflight.ps1 -Install`). It restores Python, uploader and dashboard (pnpm) dependencies and builds the runtime wheel. Takes several minutes on first run (longer on Windows).
   On an already prepared clone, reuse dependencies and the current wheel: run
   `fabric/tools/deploy_ml_artifacts.py --check-local` using the project `.venv`,
   then the selected deployment command with `--preflight` (`-Preflight` on Windows).
   Do not unconditionally repeat `-Install` / `--install`: it reinstalls packages,
   including a full `npm ci`. Plain preflight also rebuilds the wheel and uploader;
   it is not required for a normal resume. If artifact validation fails, report the
   specific mismatch before rebuilding or replacing artifacts.
3. **Deploy.** `sh scripts/deploy.sh --lane all --mode Autopilot --tenant <id> --capacity <name> --workspace <name> --lakehouse <name>` (Windows: `.\scripts\deploy.ps1 -Mode Autopilot -Tenant <id> -Capacity <name> -Workspace <name> -Lakehouse <name>`), run in this session's shell with the values from step 1b. Do not wait at an interactive/Autopilot handoff; Autopilot is requested explicitly. Framing "waiting for Lakehouse tables" messages are expected replication lag, retried automatically for about 5 minutes. Other lanes: `--lane foundation|app|ml|analytics`.
4. **If it fails or stops,** do not restart. Resume the same run (below).
5. **Resume** a stopped run with the printed command: `sh scripts/deploy.sh --lane <lane> --resume <run-id>`. Runs and evidence live under ignored `fabric/build/deployments/`.
   New runs verify per-stage/per-job checkpoints before skipping completed work. Do not
   rerun preflight or run two processes for the same run ID. Legacy runs without checkpoints
   cannot resume lane all: choose the remaining narrow lane, adding `--notebooks-done` for
   analytics when notebook execution already succeeded.
6. **Report** the uploader app URL, dashboard URL, run ID, elapsed time and per-phase timings, all printed at the end of the run and saved to `fabric/build/deployments/<run-id>/summary.md` (the cumulative `fabric/build/deployment-summary.md` mixes every run; do not use it for URLs).

## Dashboard connector
`apps/predictive-maintenance-dashboard/rayfin/rayfin.yml` ships with all-zero connector IDs. A fresh analytics deployment requires explicit Rayfin CLI connector binding to the deployed semantic model, done only after the semantic model exists. Rayfin CLI JSON output may carry a leading project-root banner; strip only that banner before parsing.

## Demo steps after deployment (optional)
Lane all already ran notebooks 00-03 and approved model v1. To demo more data: upload more logs from `data/rawlogs` (e.g. SITE-02) in the uploader App, wait a couple of minutes for the SQL mirror, then in the workspace run `02_operational_ingestion` and `03_score_operational` (Lakehouse as default) and refresh the dashboard.

## Troubleshooting
- Failed notebook jobs require inspection, then explicit `--retry-failed-notebooks`
  (`-RetryFailedNotebooks` on PowerShell) when resuming. Successful notebooks are not rerun.
- Unknown submission outcomes are reconciled from saved job/refresh history. If ambiguous,
  stop and inspect; never discard the checkpoint to make deployment proceed.
- An uncertain app publication requires inspecting Rayfin `up status` before explicitly
  using `--retry-publication` (`-RetryPublication`). A failed health check after a saved
  successful publication resumes verification without republishing.
- A failed framing refresh requires inspecting it and explicitly choosing a new framing
  checkpoint for `frame_model.py` only; do not restart lane all to retry one refresh.
- Direct Lake framing ("query runtime lacks ..."): verified that a one-time `POST https://api.powerbi.com/v1.0/myorg/groups/<workspace-id>/datasets/<model-id>/refreshes` with `{"type":"full"}` (token from `az account get-access-token --resource https://analysis.windows.net/powerbi/api`) completes a `DirectLakeFraming` refresh in seconds, then resume analytics. Lane all does this automatically via `frame_model.py`.
- A transient "Rayfin command returned invalid JSON" can occur on the first publish; the script now retries once automatically, otherwise resume the same run.
- Standalone analytics lane only: agents have no TTY, so its "press Enter" gate reports pending. After notebooks have run, add `--notebooks-done` (`-NotebooksDone` on PowerShell): `sh scripts/deploy.sh --lane analytics --resume <run-id> --mode Autopilot --notebooks-done`.
- Fresh SQL app: ML lane may stop with "SQL mirror dbo.LogRecords is not available in OneLake yet" (state `partial`/`prerequisite-missing`). This is replication lag, not a failure: wait 2-3 minutes and resume the same run (`--resume <run-id>`); shortcuts are then created.
- Notebook jobs need `defaultLakehouse.name` plus id/workspaceId in `executionData.configuration` (Items API `jobs/instances?jobType=RunNotebook`); other payload shapes failed.
- Standalone analytics lane stays pending (exit code 2) until the prediction tables exist; lane all avoids this by running the notebooks first.
- Wrong Node version: select Node 24. Missing Rayfin deps: `npm ci` in the app folder.
- Package-policy, access, or tenant-mismatch errors are real failures, not pending states; report them.
- `fabric/config/targets.local.json` is the saved state; do not edit it by hand.
