# LogPulseEdgev3

A one-command accelerator that deploys the **LogPulse predictive-maintenance demo** to
Microsoft Fabric: an uploader App backed by a Fabric SQL database, an ML Lakehouse with
trained and scored data, a Direct Lake semantic model and a protected dashboard.
Think **ARM/Bicep-style deployment**: give it your targets, and it creates everything.

**Fully automated, no manual steps after sign-in.** Run it from GitHub Copilot
or a terminal. Derived from LogPulseEdgev2, which stopped at a manual
notebook checkpoint; v3 runs the notebooks and the Direct Lake framing for you.
Deployment time varies by host and Fabric capacity; see [measured findings](findings.md).

## What you get

| Component | Purpose |
|---|---|
| `apps/lp-rayfin-app` | Rayfin uploader App and its managed Fabric SQL database |
| `apps/predictive-maintenance-dashboard` | Protected analytics dashboard App |
| `fabric/semantic-models` | Direct Lake semantic model `DeviceMaintenancePredictions` |
| `fabric/notebooks` | Notebooks 00-03 (load, train, ingest, score) |
| `python` | Runtime package, built into a wheel at preflight |
| `data/rawlogs` | Existing pilot device logs (SITE-01 preloaded; other sites for the demo) |
| `scripts` | Deploy and preflight entry points (`.sh` and `.ps1`) |

At the end you get the **uploader App URL**, the **dashboard URL** and a **run ID**.

## Start here

### 1. Prerequisites
Node.js **24**, Python **3.12-3.14**, Azure CLI (`az`), Git, an **active Fabric capacity**
and permission to create workspaces on it.

### 2. Choose your path

**Option A: GitHub Copilot (easiest).** Clone the repo, open the folder in GitHub Copilot
(CLI or VS Code, with terminal access) and paste:

```text
Deploy LogPulse to Fabric using the deploy-logpulse-fabric skill.
1. Inspect .env, saved targets and run evidence. Ask only for missing inputs and
   whether this is a fresh deployment or a resume; never overwrite conflicting
   configuration or start a fresh run to recover a failure.
2. Sign-ins first. In a terminal, deploy.ps1 / deploy.sh signs in itself: it always runs a
   fresh az login and one Rayfin login (both apps share it), prompting you to complete the
   browser windows, before anything is created. In an agent shell (no TTY) the script can
   only verify, so I run, with you completing the browser prompts:
   az login --tenant <FABRIC_TENANT_ID>, then the Rayfin login once (node
   node_modules/@microsoft/rayfin-cli/scripts/main login --tenant <FABRIC_TENANT_ID> from
   apps/lp-rayfin-app, started so its output is visible), then deploy.ps1 -Preflight
   (deploy.sh --preflight) to confirm both Rayfin apps report signed in. Do not create
   anything until that passes. Do not check session expiry; sign in every time.
3. Run deploy.ps1 -Mode Autopilot (deploy.sh --mode Autopilot) in my terminal: it prompts
   for tenant ID, capacity, workspace and Lakehouse (existing .env values are the
   defaults), creates or updates .env, then continues without further questions.
4. Then switch to Autopilot and run unattended: lane all for a fresh run, or resume
   the selected run from its checkpoints (legacy run: only the unfinished narrow lane).
Reuse installed dependencies and a current validated wheel: on a prepared clone run
fabric/tools/deploy_ml_artifacts.py --check-local with the project .venv and the
deployment's --preflight check; use preflight -Install/--install only for first-time
setup or missing dependencies. On failure, stop with the exact resume command.
Record per-phase timings. Report the app URL, dashboard URL, run ID and elapsed time.
```

The skill lives in [`.github/skills/deploy-logpulse-fabric`](.github/skills/deploy-logpulse-fabric/SKILL.md)
and calls the repo scripts, so the whole repo must be local. Never paste passwords or tokens into chat.

> **Model choice:** use **Claude Sonnet 5.5** (`claude-sonnet-5.5`) for this deployment. Auto or
> router modes (for example Fusion) can route to GPT models that, in testing, opened extra
> terminals, skipped the config prompt and stalled the run. Select the model explicitly in
> Copilot before pasting the prompt above, or use Option B.

**Option B: terminal.** Copy `.env.example` to `.env` and fill in the four values
(literal `KEY=VALUE`, no quotes, no credentials):

| Key | Value |
|---|---|
| `FABRIC_TENANT_ID` | **Mandatory.** In Fabric: Help and Support > About Fabric, copy the GUID after `ctid=` in Tenant URL |
| `FABRIC_CAPACITY_NAME` | Your active capacity |
| `FABRIC_WORKSPACE_NAME` | New name, or an existing one you administer/contribute to on that capacity |
| `ML_LAKEHOUSE_NAME` | e.g. `xraypmmlLH` |

![Help and Support with About Fabric open; the Tenant URL contains the tenant ID after ctid=](images/fabric-tenant-id.png)

Then run:

```powershell
# Windows (PowerShell)
.\scripts\preflight.ps1 -Install      # one time: .venv, npm/pnpm deps, runtime wheel
az login --tenant <TENANT_ID>
.\scripts\deploy.ps1 -Mode Autopilot
```
```sh
# macOS / Linux
sh scripts/preflight.sh --install
az login --tenant <TENANT_ID>
sh scripts/deploy.sh --mode Autopilot
```

Sign-ins: in a terminal, every run starts with a fresh `az login` and one Rayfin browser
sign-in (shared by both apps); there is no session-expiry check.
Typical flow: preload, notebooks 00-01 and the early model and dashboard publish run in
parallel, then notebooks 02-03, a short wait until Direct Lake can see the tables, and framing.
If a run stops, resume it with `--resume <run-id>` (`-Resume <run-id>` on Windows);
completed steps are skipped. First-time Windows preflight is slower (many small files;
Defender scanning can add minutes).

**Already prepared this clone?** `-Install` / `--install` always repeats the package
restores, including `npm ci`; it is not a dependency-cache check. Do not repeat it
for a normal resume. Plain `preflight.ps1` skips installs but still validates data
and rebuilds the uploader and wheel. To validate existing ML artifacts without
rebuilding, use the project `.venv` to run `fabric/tools/deploy_ml_artifacts.py
--check-local`, followed by the selected deployment's `--preflight` check.
Complete browser sign-ins before leaving a deployment unattended, and keep the
terminal open and the computer awake.

Deployment-only Python dependencies are listed in `fabric/requirements-deploy.txt`;
they are not added to the Spark runtime wheel. Existing clones need these dependencies
in `.venv` too: `.\.venv\Scripts\python.exe -m pip install -r fabric\requirements-deploy.txt`
on Windows, or `.venv/bin/python -m pip install -r fabric/requirements-deploy.txt` on macOS/Linux.
OneLake transfers use the Python SDK with cached `az login` credentials, rather than
launching Azure CLI for every file operation. Each transfer and remaining Python-helper
CLI invocation prints its elapsed time; SHA-256 readback verification is retained.

## What the deployment does

| Stage | What happens | Typical time |
|---|---|---|
| Foundation | Create/reuse workspace and Lakehouse | ~1 min |
| App | Build and publish the uploader App and its SQL database | ~3-5 min |
| Preload | Load SITE-01 logs (XR-CHEST-0001, XR-CHEST-0008) into the SQL database (idempotent) | ~2 min |
| ML upload | Upload data, wheel, config and notebooks; wait for the SQL mirror; create `appdata` shortcuts | ~2-5 min |
| Notebooks | Run 00 load (~2 min), 01 train (~2 min), 02 ingest (~3 min), 03 score (~2 min) | ~9 min |
| Analytics | Create the semantic model, run the one-time Direct Lake framing, publish the dashboard | ~3 min |

Re-running is safe. Evidence for each run is written to `fabric/build/deployments/<run-id>/`
and saved target state to `fabric/config/targets.local.json` (both git-ignored).

### Resume without repeating completed work

Use the **same run ID**, without rerunning preflight or starting a second deployment:

```powershell
.\scripts\deploy.ps1 -Resume <run-id> -Mode Autopilot
```
```sh
sh scripts/deploy.sh --resume <run-id> --mode Autopilot
```

New runs save atomic checkpoints in `run.json` and `checkpoints/*.json` under their run
directory, with input fingerprints, target/resource/job IDs and timestamps. Helpers use
that run's `targets.json`, so an interrupted helper cannot lose a newly created model ID
when the orchestrator resumes. Run only one deployment process for a given run ID.

| Stage | Resume behavior |
|---|---|
| Workspace/Lakehouse | Verify saved IDs and capacity; do not recreate verified resources |
| Uploader/dashboard | Verify saved identity and health; skip publication when source/binding inputs match |
| Each uploaded file | Match local SHA-256 and remote ETag/length; skip transfers for an unchanged verified version |
| Notebook definitions | Verify execution-relevant remote content; skip republishing verified definitions |
| Each SQL log upload | Read-verify its identity and record keys; write only missing records, not completed uploads |
| SQL mirror/shortcuts | Retry only mirror prerequisites for up to 10 minutes; never repeat the entire ML upload while waiting |
| Each notebook job | Reconnect to its exact job ID; skip successful jobs, including training |
| Semantic model | Read back its definition fingerprint; reuse it unless an allowed definition update is needed |
| Direct Lake framing | Reconnect to the exact refresh request ID; do not submit another completed/in-flight refresh |

Changed notebook execution inputs stop resume rather than silently retraining. Restore
the recorded inputs, or deliberately start a new run after checking existing jobs.
Changed or missing remote identities, malformed checkpoints and real permission failures
also stop; they are not treated as replication lag.

For a **known failed notebook**, inspect the failure first, then explicitly retry only
failed jobs with `-RetryFailedNotebooks` / `--retry-failed-notebooks` on the resume command.
An uncertain job submission is reconciled against its saved job-history baseline; if no
single matching job can be identified, deployment stops instead of submitting another.

For an **uncertain app publication**, inspect Rayfin `up status` first. Only if another
publication is needed, add `-RetryPublication` / `--retry-publication` to resume. A successful
publication followed by a failed health check resumes verification without republishing.
A failed framing refresh requires inspection and an explicitly chosen new framing
checkpoint for `frame_model.py` only, not a new full deployment.

**Older runs:** runs created before stage/job checkpoints cannot safely resume `lane all`.
Resume only the remaining narrow lane. If notebooks already succeeded and only analytics
remains, use `-Lane analytics -Resume <run-id> -NotebooksDone` (or
`--lane analytics --resume <run-id> --notebooks-done`). The old `notebooksDone` flag alone
is not treated as evidence for individual notebook jobs.

## Verify

Open the dashboard URL (protected sign-in) and check the latest scoring run, site/machine
risk and uploads. In the workspace you should see the Lakehouse, five notebooks, the SQL
database, the semantic model and the two Apps.

![Semantic model and dashboard App in the ML workspace](images/workspace.png)

![Predictive-maintenance dashboard with scoring-run metrics and site risk](images/dashboard.png)

Names and values in screenshots are examples; yours will differ.

## Demo: add more logs and re-score (optional)

1. Open the uploader App URL and sign in.

   ![Sign In](images/signin.png)

2. Choose **Save to Fabric** for more logs from `data/rawlogs` (for example `SITE-02`).

   > **Do not upload the SITE-01 logs for `XR-CHEST-0001` and `XR-CHEST-0008`.** The deployment
   > already preloaded them. Uploading one again through the App adds a second copy, and
   > `02_operational_ingestion` then fails with `Duplicate event IDs in complete mirrored
   > histories`. Use other sites (such as `SITE-02`) for the demo.

   ![Monthly device log selected for preview before Save to Fabric](images/savelogs.png)

3. Wait a couple of minutes, then check the mirrored `LogUploads` / `LogRecords` through the
   Lakehouse `appdata` shortcuts.

   ![Mirrored LogUploads manifests visible through the Lakehouse shortcut](images/morelh.png)

4. In the workspace, open `02_operational_ingestion` and **Run all**, then `03_score_operational`
   (Lakehouse attached as default).

   ![Operational ingestion notebook](images/operational.png)
   ![Scoring notebook](images/score.png)

5. Check the new `batch_predictions` row, then refresh the dashboard.

   ![Batch-prediction row produced by scoring](images/batchinference.png)

## Troubleshooting

- **"SQL mirror ... not available in OneLake yet":** replication lag on a fresh database; the
  deploy waits and retries, or resume the run after a few minutes.
- **"Rayfin command returned invalid JSON":** transient; it retries once, otherwise resume.
- **"Duplicate event IDs in complete mirrored histories" in `02_operational_ingestion`:** a
  preloaded SITE-01 log (`XR-CHEST-0001` / `XR-CHEST-0008`) was uploaded again through the App.
  Delete the extra `dbo.LogUploads` row and its `dbo.LogRecords` rows (same `upload_id`) from
  the SQL database, wait a couple of minutes for the mirror, then re-run `02` and `03`.
- **Sign-in required:** run `az login --tenant <TENANT_ID>`; Rayfin prompts in a terminal.
- **Wrong Node version:** select Node 24. **pnpm can't reach the registry:** use
  `npx --yes pnpm@10.15.1 install --frozen-lockfile` (preflight already does).
- **Tenant, access or capacity errors are real failures,** not pending states.
- Do not edit `fabric/config/targets.local.json` by hand.

## Boundaries

- MVP accelerator on synthetic pilot data, not a production-readiness certification.
- Only SITE-01 (`XR-CHEST-0001`, `XR-CHEST-0008`) is preloaded; do not re-upload those logs.
  Other sites are uploaded through the App for the demo.
- Deployment never generates data. Notebook execution and semantic-model framing are
  intentionally automated here (v2 left them manual).
- Agents: see [SKILL.md](.github/skills/deploy-logpulse-fabric/SKILL.md) for rules and stop conditions.
