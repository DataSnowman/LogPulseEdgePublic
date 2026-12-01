# multiOS: Windows PowerShell parity with macOS/sh

**Goal:** `scripts/deploy.ps1` and `scripts/preflight.ps1` should give the same result and a
similar experience as `deploy.sh` and `preflight.sh` (about 20 min on macOS, fresh workspace,
lane all, no manual steps). **Status:** macOS verified end to end. Windows first test was
slower and less smooth; `preflight.ps1` is untested beyond that first run. Troubleshoot next.

## Known observations (Windows first run)
- Preflight took much longer than on macOS. Cause not measured.
- Deployment was still running when last reported; where it spent time is unknown.

## Troubleshooting checklist
0. **Terminal hang:** the run froze in the Intelligent Terminal. Re-run from plain PowerShell / Windows Terminal. Check for a hidden interactive prompt (Rayfin login in particular, which needs a TTY) and for output buffering; consider making child processes non-interactive or adding timeouts.
1. **Time each preflight step** (python venv, `pip install -e python`, `pip install python-tds ...`,
   `npm ci` uploader app, `npx pnpm install` dashboard, app build, wheel build). Compare with Mac.
   Suspects: Defender real-time scanning (try excluding the repo and `.venv`), `npx --yes pnpm`
   re-download each run, `npm ci` on many small files.
2. **Python lookup** in `preflight.ps1` (`python`, `python3`, `py`): the Microsoft Store alias can
   pass `Get-Command` but fail; confirm 3.12-3.14 is the one chosen.
3. **`.venv\Scripts\python.exe`**: confirm `deploy.mjs` finds it (win32 branch) and the helpers run
   from it, not system Python.
4. **`python-tds` + `pyOpenSSL<24.3` + `certifi`** on Windows: run `fabric/tools/preload_logs.py --dry-run`
   against a deployed DB; check TLS/host validation and the Entra token via `az`.
5. **`.cmd` shims**: `az.cmd`, `npm.cmd`, `npx.cmd` via `spawnSync` (needs `shell: true`); check
   quoting of args with spaces or `<`/`>` (e.g. `pyOpenSSL<24.3` in PowerShell, which is quoted).
6. **Rayfin login** and keychain/token cache on Windows (the CLI has `--encryption-fallback-enabled`
   if the OS store fails); confirm one login covers both apps.
7. **pnpm** step on Windows with a proxied registry (corepack fallback used by preflight).
8. **Path and line-ending issues**: CRLF in `.sh`/`.py`/`.json`, long paths (`node_modules`), the
   PowerShell here-string temp file used for the data validation in `preflight.ps1`.
9. **Notebook runs, mirror wait, framing, dashboard publish**: compare stage timings to macOS
   (00 ~110s, 01 ~120s, 02 ~180s, 03 ~120s).
10. **`deploy.ps1`** flags: `-Lane -Resume -Mode -Preflight -NotebooksDone`; confirm each maps to the
    `--` flags in `deploy.mjs`, and that `-Mode Autopilot` skips the handoff.
11. **Reset state before each fresh test:** reset both `apps/*/rayfin/rayfin.yml` to pristine (zeroed
    connector IDs, no hosting URLs), delete `fabric/config/targets.local.json` and `rayfin/.deployments.json`.

## Parity targets
- Same flags, same outputs, same evidence under `fabric/build/deployments/<run-id>/`.
- Preflight installs the same dependency set on both OSes.
- Same README Quick start steps; no Windows-only manual workaround.
- Record any Windows-specific workaround here, then fold it into the scripts and `SKILL.md`.

## Log of Windows test runs
| Date | Result | Notes |
|---|---|---|
| 2026-11-23 | Partial | Slow preflight. Terminal (Intelligent Terminal) froze/hung during the run; everything deployed except the Rayfin dashboard (analytics lane) |
| 2026-11-24 | Preflight OK | `preflight.ps1 -Install` passed in 898s (~15 min), Python 3.14 picked, venv/wheel/data check fine. Cold: pip+`npm ci` ≈ 690s total, `npx pnpm@10.15.1` ≈ 115s (warm 4s), tsc 47s (warm 6s). Warm pip -e 23s. Registry is a Microsoft proxy; Defender real-time is on (can't read exclusions without admin). Slowness = cold network/Defender scanning, not script logic. Added per-step `[Ns]` timing to `preflight.ps1` (`Write-Step`). |
| 2026-11-24 | Complete (~65 min wall, run `202611241907093-27f1cff2`) | Preflight 526s (`npm ci` 442s). Notebooks 00-03 ≈ 10 min, run twice by mistake (fixed: `state.notebooksDone`). Analytics blocked ~40 min: (1) stale stripped dashboard `rayfin.yml`/`connectors.ts`/`schema.ts` left by an earlier run (restore from git); (2) Rayfin login is per app folder and the dashboard (pnpm) has no `keytar` (build script ignored), so `rayfin login` needs `RAYFIN_ENCRYPTION_FALLBACK_ENABLED=true`; without a login `connector add` waits silently under the script instead of failing. Final analytics resume `-Lane analytics -Resume <id> -NotebooksDone`: 331s. |

**2026-11-24 fresh run, new workspace `LogPulseEdgev3` (run `202611242142574-5b902c2d`): Complete, ~94 min wall incl. debugging (notebooks ~11 min, analytics ~4.5 min on the final resume).** Findings:
- Rayfin uploader (npm) and dashboard (pnpm) share `~\.rayfin\cache.bin`. pnpm ignored the `keytar`/`@azure/msal-node-*` native builds, so the dashboard fell back to a plaintext cache and each login clobbered the other. Fixed by allowing the builds in `pnpm-workspace.yaml` and running `pnpm rebuild` (plus `prebuild-install` for keytar). `preflight` should do this.
- `fabric/tools/upload_wheel.py`: `upload_data(etag=..., match_condition=...)` leaked `etag` to `requests` (`TypeError`). Now `create_file(if_none_match="*")` + `append_data` + `flush_data(if_match=...)`. The unit tests use a fake transport and did not catch it.
- `fabric/tools/frame_model.py`: the framing `Location` host is a regional `*.analysis.windows.net`, not `api.powerbi.com`; the check now accepts both.
- A stale `apps/predictive-maintenance-dashboard/rayfin/.deployments.json` from a previous workspace blocks analytics ("registry belongs to another target"); clear it before a fresh run.
- `notebooksDone` skip path (deploy.mjs) is still untested.

**Windows fixes still to fold into scripts:**
- Done 2026-11-24: per-phase budgets (Rayfin app 300s each, Fabric data/items/processing 600s) reported as `BUDGET EXCEEDED` and recorded as `over-budget` in `deployment-timings.json`; hard child timeouts at ~2x budget (publish/analytics 600s, upload/preload 1200s, notebooks 1800s) fail with the resume command. Preflight (`.ps1`/`.sh`) now rebuilds keytar/msal native modules for the pnpm dashboard so one Rayfin sign-in serves both apps.
- Not done: parallelizing the dashboard build with the notebooks, and `npm ci` tuning. Needs sub-phase profiling first; notebooks alone (~10-11 min) already exceed the 10 min data budget.
- Done 2026-11-24: `deploy.mjs` auth gate now signs in to every Rayfin app the lane uses (uploader and dashboard) before anything is created, then prints the `.env` values for confirmation (`--yes` skips; no TTY skips), archives a stale dashboard `.deployments.json` on a fresh lane-all run. Test: `rayfinAppsForLane` in `deploy.test.mjs`. Applies to both `.ps1` and `.sh` since both call `deploy.mjs`.
- Remaining older items: restore dashboard connector files before a fresh run; `rayfin connector add` should fail fast with no login (child timeouts now cap it).

**Preflight findings:** no script bug found; add Defender exclusions for the repo and `.venv` (admin) and re-measure `npm ci` separately. Items 1-2, 7-8 checked; 3-6, 9-11 still open.

**Next:** on Windows, resume the same run (`.\scripts\deploy.ps1 -Lane analytics -Resume <run-id> -Mode Autopilot`) from a plain PowerShell window, and capture the output. Check whether the freeze was the terminal host or a blocked prompt (Rayfin browser login, `pnpm`/`npm` waiting for input).

## Run 202611242306356-86a53a38 (fresh, LogPulseEdgev37, 2026-11-24): what must be smoother
Timings: Rayfin uploader publish 308s (budget 300); ML artifact upload 205s; SITE-01 preload 138s; notebooks 00/01/02/03 = 137/241/119/181s; Data, items and processing 1183s (budget 600, EXCEEDED).
1. Fresh-run hygiene gap: analytics failed with "Dashboard connector targets a different model" because the dashboard `rayfin.yml`, `connectors/maintenance/schema.ts` and `src/lib/connectors.ts` still held the previous run's binding. Only `.deployments.json` and `targets.local.json` were archived. Fix: archive and `git checkout` these three files on a fresh lane-all run when the workspace changes.
2. Failure found late: the connector check ran only after ~20 min of notebooks. Fix: run the connector/registry compatibility check in the preflight gate, before anything is created.
3. Gap of ~60s between notebooks (client-side: `getDefinition` long-running operation, job list, then submit, per notebook). Fix: prefetch definitions and job lists while the previous notebook runs; consider running independent notebooks in parallel or sharing a Spark session.
4. `--lane all --resume` replays the uploader publish and ML upload before reaching analytics (several minutes). Fix: skip finished stages from checkpoints, as already done for notebooks via `notebooksDone`.
5. Big gap between the last notebook and the semantic model/dashboard step; profile it.
6. The Enter handoff message prints even with `-Mode Autopilot`; reword.
7. `deploy.ps1` needs a TTY for the `.env` prompt; agent shells cannot answer it, so the user was left waiting. Use an interactive prompt (ask_user) for inputs, then run with `.env` set.
8. Create the semantic model with the other Fabric items (notebooks/lakehouse) while the Rayfin publish runs; the analytics stage should then only frame/refresh it and bind the connector (suggested by user).

Result: complete. Uploader https://<app-host>.webapp.fabricapps.net, dashboard https://<app-host>.webapp.fabricapps.net. Wall: provisioning 35s, uploader publish 308s (over), ML upload+notebook publish 306s, preload 143s, notebooks 692s, data/items/processing 1183s (over 600), analytics lane 579s (over 300; dashboard rayfin up ~4.5 min). Failed attempt: lane all --resume replayed uploader publish; use -Lane analytics -Resume <id> -NotebooksDone.

## Run 202611242349595-5169135e (fresh, LogPulseEdgev39, 2026-11-24): 30-minute attempt

Result: complete in about 20 minutes wall time (15:49 to 16:10), including one framing failure and a resume.

Changes validated by this run:
- Semantic model and dashboard publish (`deploy_analytics.py --deploy --early`) now run in parallel with notebooks 00-03; the early publish took about 2 minutes. Fabric accepts creating the Direct Lake model before the tables exist.
- Notebook polling delays are capped at 5 s (`POLL_MAX_DELAY_SECONDS`); notebooks ran in 88/119/119/84 s.
- A fresh run restores the dashboard connector files to the shipped placeholders (backup under `fabric/build/binding-backups/`).
- `--resume` skips straight to analytics once `state.notebooksDone` is set.
- Interactive runs always sign in fresh (`az login` and Rayfin login) at the start; agent shells only verify.

Open issue found: the first framing refresh failed ("source tables either do not exist") because the model predates the notebook tables; a refresh about 2 minutes later succeeded. `deploy.mjs` now retries framing once after 90 s with a fresh framing checkpoint (not yet exercised end to end). Data, items and processing took 689 s against the 600 s budget. The `.sh` scripts, README and SKILL.md have not yet been updated for these changes.

### Update after v38 (LogPulseEdgev38, run 202611250036536-3b00d7da)
- New `deploy_ml_artifacts.py --stage config` writes the ingestion config before the SQL mirror exists, so notebooks 00-01 now run in parallel with the SQL preload/mirror shortcuts and the early model and dashboard publish; notebooks 02-03 follow. Notebook timings: 70/137/130/95 s.
- The first framing refresh still fails for about 2 minutes after notebook 03 ("source tables ... do not exist": batch_predictions is not yet visible to the early-created model). `deploy.mjs` now polls framing every 10 s (up to 30 attempts) with a fresh framing checkpoint per attempt; v38 succeeded on the 5th attempt.
- A first run stopped early because the config-stage evidence lacked `app_source`; fixed. The resume replayed the uploader and artifact verification (~2 min), so v38 wall time (~25 min including that failure) is not a clean measurement of the new flow. A clean fresh run is still needed.
- `.sh` wrappers call `deploy.mjs`, so the orchestration changes apply to macOS/Linux unchanged.
