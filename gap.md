# Deployment prompt-flow gaps and fixes

Findings from the Fusion (GPT-routed) vs Claude Sonnet 5.5 deployment comparison on macOS,
2026-11-25. Review of commit `182ad14` ("fixed?") plus follow-up fixes.

## What the review of `182ad14` confirmed
- `--tenant/--capacity/--workspace/--lakehouse` (`-Tenant` etc. on PowerShell) and `--yes` replace the
  `.env` prompts when there is no TTY. A changed workspace archives the saved targets.
- Framing exits with code 3 when Lakehouse tables are not visible yet; the deploy retries about
  5 minutes with a clear "waiting" message.
- A run-scoped `summary.md` prints the uploader URL, dashboard URL, workspace and Lakehouse links,
  elapsed time and the per-phase timing table.
- `SKILL.md` now asks for the four values in the CLI prompt every time and forbids pop-up terminals.

## Gaps found and how they were fixed (`scripts/deploy.mjs`)
1. **Hand-edited `.env` broke the run.** Workspace change was detected only against the old `.env`
   value, so editing `.env` first gave "Configured workspace.name conflicts with the saved run".
   Fix: also compare the `.env` workspace name with `fabric/config/targets.local.json`
   (`workspaceDiffersFromSaved`, `savedTargetsNameOtherWorkspace`) and archive the saved targets
   on a mismatch. Resume runs are unchanged.
2. **Flags skipped the confirmation.** By design: the agent's CLI form is the confirmation.
   The script now prints "Using deployment values passed as flags (confirmed in the CLI prompt)"
   and still prints the configuration.
3. **No tests for the new behavior.** Added:
   - `scripts/deploy.test.mjs`: saved-workspace detection; piped answers delivered in order.
   - `fabric/tools/test_job_checkpoints.py`: failed refresh for missing tables raises
     `TablesNotReady` and `frame_model.py` exits 3.
4. **Prompts dropped answers.** Each prompt created its own readline interface, and lines that
   arrived before a question was pending were discarded. Fix: one shared `ask()` that queues
   early answers and tolerates closed input (an EOF crash was found and fixed during testing).
   Verified over a real pseudo-terminal: four answers sent at once arrived in order.

## Other observations
- Azure CLI's subscription-selection prompt blocks piped runs when the script runs `az login` in a
  TTY. Setting `AZURE_CORE_LOGIN_EXPERIENCE_V2=off` for that run avoided it. Not changed in the
  scripts; in the agent-shell flow the agent runs `az login` itself, which does not prompt.
- Early framing attempts fail until notebook 03 creates `batch_predictions`; this is expected
  replication lag and the deploy retries automatically.
- Fusion/auto routing to GPT models opened extra terminals, skipped the config prompt and stalled
  runs. The README now recommends selecting Claude Sonnet 5.5 explicitly.

## Verified deployment (macOS)
- Run `202611251816122-630eb547`, workspace `LogPulseEdgev41macFusion`, lane all, Autopilot.
- Total 876.9 s (14 min 37 s) after sign-ins; notebooks 00-03, framing and dashboard all complete.

## Not yet verified
- A full live deploy with the new prompt changes (unit tests and a pseudo-terminal check only).
- The Python test suite under `pytest` (not installed); `unittest` framing tests pass.
- The Windows scripts (`deploy.ps1`) were reviewed but not run.
