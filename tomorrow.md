# Tomorrow: test the faster deploy on Windows and macOS

Context: on 2026-11-24 the LogPulse Fabric deployment was reworked for speed and fewer
mid-run surprises. These changes are committed and pushed, but only partly validated.

## What changed (all in `scripts/deploy.mjs` unless noted)
- **Sign-in up front, every time.** In a terminal, the run starts with a fresh `az login` and one
  Rayfin login (shared by both apps), with a message before each browser window. No session-expiry
  check. Agent shells (no TTY) only verify; the user signs in first (see the README prompt).
- **Parallel flow (lane all).** After the uploader publish and ML artifact upload, a new
  `deploy_ml_artifacts.py --stage config` writes the config. Then notebooks 00-01, the SQL preload
  plus mirror shortcuts (`--stage source`) and an early semantic model and dashboard publish
  (`deploy_analytics.py --deploy --early`) run together. Notebooks 02-03 follow, then framing and verification.
- **Framing poll.** The early-created model cannot see `batch_predictions` for ~2 min after notebook 03.
  Framing is retried every 10 s (up to 30 times, fresh checkpoint each time).
- **Notebook polling** is capped at 5 s (`POLL_MAX_DELAY_SECONDS` in `fabric/tools/deploy_notebooks.py`).
- **Fresh-run hygiene.** Dashboard connector files are restored to the shipped placeholders
  (backup under `fabric/build/binding-backups/`); the stale dashboard registry is archived.
- **Resume** skips straight to analytics when `state.notebooksDone` is set.
- Timeouts/budgets per phase; see `PHASE_BUDGET_SECONDS` and `CHILD_TIMEOUT_MS`.

## What was measured (Windows, v38/v39)
- v39: ~20 min wall including one framing failure and a resume. v38: notebooks 70/137/130/95 s.
- No clean uninterrupted fresh run of the new flow has been timed. Target is ~15 min.

## Not yet verified
- The interactive always-fresh sign-in path (this run's Rayfin sign-in was done manually).
- The new framing poll (v38 used the earlier 6-attempt retry; it passed on attempt 5).
- Anything on macOS with this change set. `.sh` wrappers call `deploy.mjs`, so logic is shared.
- Whether notebooks 00-01 genuinely need nothing from the SQL mirror (it worked on v38; keep an eye out).

## Test plan
1. Pull the commit. Windows: `.\scripts\preflight.ps1` (add `-Install` only on a new clone).
   macOS: `sh scripts/preflight.sh` (`--install` first time).
2. Windows: `.\scripts\deploy.ps1 -Mode Autopilot`. macOS: `sh scripts/deploy.sh --mode Autopilot`.
   Use a new `FABRIC_WORKSPACE_NAME` (e.g. LogPulseEdgev41) and archive `fabric/config/targets.local.json`
   so the run is fresh. Complete the two browser sign-ins when prompted.
3. Do not touch it while it runs. Record `fabric/build/deployments/<run-id>/source/fabric/build/deployment-timings.json`
   and `fabric/build/deployment-summary.md`.
4. Check: both app URLs load, the dashboard shows 2 machines scored (XR-CHEST-0008 about 21.9%).
5. If it fails, do not restart; resume the same run with the printed command.

## Likely follow-ups
- If framing still takes several minutes, poll for table visibility instead of retrying framing.
- Uploader publish takes ~5 min (budget 300 s); profile the Rayfin build/publish steps.
- Windows `npm ci` in `preflight -Install` is slow (9-15 min); cause not confirmed.
- Update the "Data, items and processing" 600 s budget if the parallel flow still exceeds it.
- Run log lives in `multiOS.md`.
