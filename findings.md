# Deployment findings (MSIT tenant, macOS and Windows)

Date: 2026-11-24. Covers a fresh `--lane all --mode Autopilot` deployment on macOS (completed) and
a Windows (Lenovo) run that was still going after 2+ hours.

## 1. How the deployment is built

`deploy.ps1` and `deploy.sh` are thin wrappers that share the same code. Both run
`node scripts/deploy.mjs`, so there is no Windows-specific or Mac-specific logic.

| Layer | Runtime | Role |
|---|---|---|
| `scripts/deploy.ps1`, `scripts/deploy.sh` | shell | Check Node 24, then launch `deploy.mjs` |
| `scripts/deploy.mjs` | Node | Orchestration, run state, resume; calls the Rayfin CLI to publish both apps |
| `fabric/tools/*.py` | Python (`.venv`) | `deploy_ml_artifacts`, `deploy_notebooks`, `run_notebooks`, `preload_logs`, `frame_model`, `deploy_analytics`, `upload_wheel` |
| `az` CLI | Python (spawned) | Every Fabric call and token fetch from the helpers (`run_az` in `upload_wheel.py`) |

## 2. Failures hit on the MSIT tenant, and their fixes (commit `7b9b9a7`)

The URL allowlists only knew the public Fabric hosts.

| Symptom | Cause | Fix |
|---|---|---|
| `Unexpected Fabric API URL: https://df-msit-scus-redirect.analysis.windows.net/...` | Operation redirect host did not start with `wabi-` | `deploy_notebooks.py` accepts `df-*-redirect.analysis.windows.net` |
| `Unexpected Fabric API URL: https://msitapi.fabric.microsoft.com/...` | Notebook job URLs use the MSIT API host | `deploy_notebooks.py` accepts `msitapi.fabric.microsoft.com` |
| `Unexpected dashboard hosting URL` | Hosts are `*.webapp.msit.fabricapps.net` | `deploy_analytics.py` accepts that suffix |
| `Rayfin sign-in is required` / `node exited 1` | Stale gitignored files from an earlier deployment pinned the old tenant (`.env.local`, `rayfin/.env`, `rayfin/.deployments.json`, `targets.local.json`) | Move them aside before a fresh run, then `rayfin login --tenant <id>` |

## 3. Lessons: do not re-run the full lane

- When a run fails late, resume with the **narrowest lane**. After the notebooks and
  framing have succeeded, use `--lane analytics --resume <run-id> --notebooks-done`.
- A failed poll does not stop the Fabric job. A failed URL check let the first notebook 00 job run to
  completion, and the next resume submitted it again, so 00 ran three times (17:21, 17:25, 17:44 UTC).
- Resuming with `--lane all` re-runs the SQL preload and notebooks 00-03. It re-ran 01, which
  registered an unapproved model v2.

## 4. Preloaded logs must not be re-uploaded

The deployment preloads SITE-01 `XR-CHEST-0001` and `XR-CHEST-0008`. Uploading one of those
files again through the app adds a second copy (a 13th upload, 12,893 records). Notebook 02 then
fails with `Duplicate event IDs in complete mirrored histories`.

The fix was T-SQL against the Fabric SQL database: delete the duplicate `dbo.LogRecords` rows and the
`dbo.LogUploads` row for the same `upload_id` in one transaction (back to 12 uploads, 11,860 records),
wait for the mirror, and re-run 02 and 03. The README now documents this.

## 5. Timings

macOS, clean path (about 30 minutes):

| Step | Time |
|---|---|
| App publish and ML upload | ~18 min |
| Notebook 00 / 01 / 02 / 03 | 133 s / 180 s / 243 s / 178 s (~12 min, four separate Spark sessions) |
| Semantic model framing | seconds |
| Dashboard publish (analytics lane) | ~70 s |

`preflight_seconds` inside `deploy_notebooks.py` is about 110 s on every invocation.

Windows (Lenovo), not measured per step:

- `npm ci`: 442 s (about 1 minute on the Mac). `node_modules` is about 1.1 GB.
- Preparing to deploy: about 15 minutes.
- Full deployment: still running after 2+ hours.

## 6. Why Windows is probably slow (unconfirmed)

- Every Fabric call and token fetch spawns `az`, which is a Python program. There are about 48 `az` call
  sites across the deploy code. On Windows each start is several seconds with Defender scanning it.
- `npm ci` and the pnpm install write thousands of small files. Defender real-time scanning, a slow
  registry or proxy, or a OneDrive-synced folder would each explain the 442 s.
- Nothing here has been timed per call on the Lenovo. Profile first.

## 7. Suggestions to reach a 15-20 minute target

1. **Replace `az` subprocesses with direct HTTPS calls** using one cached token (or `azure-identity`). This is the biggest expected win on Windows.
2. **Profile one Windows run** with a timing log per `az` call to confirm where the 2 hours go.
3. **Collapse notebooks 00-03 into one Spark session or pipeline run.** Four sessions cost about 12 minutes.
4. **Cache the 110 s notebook preflight** instead of repeating it on every invocation.
5. **Skip current dependencies:** in `preflight`, skip `npm ci` and `pnpm install` when `node_modules` is newer than its lockfile, and use `--no-audit --no-fund --prefer-offline`.
6. **Ship pre-built artifacts** (wheel, `node_modules` or a bundled CLI) from CI so users skip local installs.
7. **Make URL checks environment-aware** (public, MSIT, sovereign clouds) or configurable, to avoid per-tenant allowlist edits.
8. **Track submitted notebook jobs** in the run state so a resume attaches to an existing job instead of resubmitting.
9. **Windows host checks:** exclude the repo folder, the npm cache and the Node folder from Defender; check `npm config get registry`; keep the repo out of OneDrive.

## 8. Repo hygiene before going public

- The `.bak` files and `rayfin.yml` binding changes were removed before commit. `*.bak` is now gitignored.
- Still in the pushed history: a local Windows user path in `fabric/staging/pilot-gold/staging-manifest.json`,
  older workspace/Lakehouse/model GUIDs in `binding.json`, `expressions.tmdl` and `src/App.tsx`, and saved
  workspace IDs and MLflow URLs in the output of `fabric/notebooks/01_train_evaluate.ipynb`.
- No passwords, tokens, keys or SAS signatures were found.

## 9. Final result (macOS)

- The deployment completed: uploader app and dashboard are published.
- The run ID and app URLs are tenant-specific and are intentionally not recorded here. They are in
  `fabric/build/deployment-summary.md`, which is gitignored.
- Not browser-tested by the agent.

## 10. Storage-path optimization (not yet timed against Fabric)

The findings above describe the original runs, not a measured result for these changes.

- Notebook API calls already use direct HTTPS and an in-memory token cache in
  `FabricClient`. The remaining high-volume subprocess path was OneLake storage:
  file/directory existence checks, directory creation, uploads, downloads and listings.
  Each file copy previously launched Azure CLI at least twice, plus an upload for a new
  file; the number of call sites is not the number of process launches.
- The shared storage entry point now uses `azure-storage-file-datalake` in-process.
  Workers reuse their HTTP clients and share a locked, expiring storage-token cache.
  Azure CLI is still used for sign-in/token acquisition and the remaining CLI operations.
  No credentials are persisted by the new transport.
- Uploads still prohibit overwrites; each copied file is still downloaded and checked
  against its local SHA-256. Missing-path error codes are preserved so mirror lag remains
  distinguishable from permission and other failures.
- Python helpers now print per-call elapsed times for SDK storage operations and remaining
  Azure CLI invocations, including failed calls, without printing token values.
- Both preflight scripts install the same deployment requirements and use
  `npm ci --no-audit --no-fund --prefer-offline`. Routine preflight without `-Install` /
  `--install` continues to use existing dependencies; there is no timestamp-based cache.

This removes process-start overhead, not Spark startup or Fabric-side publishing time.
At this point the four separate notebook sessions, repeated ML work while waiting for
the mirror, and per-notebook resume checkpoints still needed separate work (see section 11
for the subsequent checkpoint changes). No new cloud
deployment was started to measure an end-to-end speedup; a 15-20 minute target is unverified.

## 11. Durable resume checkpoints

New runs now checkpoint resource identities, app publications, individual verified files,
notebook definitions, SQL uploads, shortcuts, individual notebook jobs, the semantic model
and its framing refresh. Checkpoint writes are atomic and separate from credentials.
Input fingerprints and remote readback/identity checks govern reuse, not a completion
flag alone. Unchanged verified files use ETag/length checks instead of another transfer.

Lane all now separates parallel app/artifact publication from SQL preload and source
binding. Only missing SQL mirror prerequisites are polled; a permission, package, upload
or notebook-definition failure stops immediately instead of repeating the full ML lane
up to 20 times.

Notebook submission intent and the prior job-history baseline are persisted before POST,
and an accepted Location is persisted before validation/polling. Resume monitors the
exact job and verifies successful jobs before skipping them. A lost response is reconciled
only when one new job is identifiable; ambiguous outcomes stop. Training is not implicitly
rerun after a later notebook fails. Failed notebooks require an explicit retry flag.
Framing uses the same principle with refresh request IDs instead of polling an unrelated
latest refresh.

An interrupted app publication with no saved result requires inspection and explicit
retry approval. If publication succeeded but health verification failed, resume only
rechecks health. Legacy runs without these checkpoints are blocked from lane-all replay;
use the narrow remaining lane instead. See the README for recovery commands and limits.
Four separate Spark sessions remain; no live deployment was run to claim a new total time.
