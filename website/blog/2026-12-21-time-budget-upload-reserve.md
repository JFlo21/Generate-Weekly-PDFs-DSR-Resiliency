---
slug: time-budget-upload-reserve
title: "Time budget now covers uploads and the hash flush (PR #464)"
authors: [operators]
tags: [python, project]
date: 2026-12-21T14:40:00+00:00
---

**Component:** Python billing pipeline (`pipeline/orchestrate.py`, `pipeline/upload.py`, `pipeline/config.py`, `pipeline/parity.py`), GitHub Actions cron. **PR:** #464.

<!-- truncate -->

## What changed

- `TIME_BUDGET_MINUTES` (165 in production) now covers **generation, the parallel upload phase and the post-upload hash flush**, not just generation.
- The group loop stops early enough to leave an **upload reserve** for the files produced so far: `UPLOAD_RESERVE_BASE_MINUTES` (default `3`, fixed slack) + files / `UPLOAD_RESERVE_FILES_PER_MINUTE` (default `50`), where files = the files generated this run or the upload legs, whichever is larger (a workbook with no upload task is still published by the workflow). With no files there is no reserve.
- `UPLOAD_RESERVE_FILES_PER_MINUTE` is a **planning rate for all per-file work after generation**: the upload, the hash save and the workflow's "Publish artifacts to Supabase" step, which runs after Python inside the same 180-minute job. It is not the raw upload speed. On the 2026-12-21 scheduled run that work took about 1.0 s per file (~60 files/min); `50` is deliberately below that.
- **No upload starts after the upload deadline:** the time budget minus two allowances. The hash-save allowance (0.25 s per queued upload) keeps the hash save after the uploads inside the budget. The publish allowance keeps the "Publish artifacts to Supabase" step inside the job limit: 0.5 s per workbook it will process (generated files or upload legs, whichever is larger; measured ~0.44 s), minus an 8-minute credit from the 15-minute runner cushion. Below 960 workbooks the publish allowance is 0. At a 165-minute budget, 1,200 files give a deadline of 158 minutes and 3,400 files about 130.5 minutes. A late upload is **deferred**: nothing is touched (the old attachment stays) and its hash is not advanced. Uploads already in progress finish; that short tail, plus any overrun of the hash save or the publish step, lands in the 15-minute runner cushion, as do the workflow's other post-steps.
- The shadow parity check, which runs between generation and the uploads, now counts the reserve as already spent, so it cannot use the minutes held back for uploads.

## Why

A manual full-reset run queued more than 3,600 uploads and was hard-killed at the runner's 180-minute ceiling in the middle of uploading. The budget only stopped generation, the uploads had no deadline, and the hash flush runs after the uploads, so that run saved no change-detection state at all.

## How it affects you

- **Run log:** when the reserve stops generation, the line reads `⏰ Time budget exhausted (upload reserve: …min elapsed + …min reserved for N file(s) to publish >= 165min)`. When uploads are deferred, one WARNING reads `⏰ Upload deadline reached (time budget minus hash-save and publish allowances): N upload(s) deferred, not started (old attachments kept, hashes not advanced). …`. Both carry counts only.
- **Sentry:** a `time_budget` breadcrumb with the counts.
- **Deferred and unreached groups:** the next run picks them up only if their data changed or their attachment is missing. After a forced run (`FORCE_GENERATION`, `REGEN_WEEKS`, `RESET_WR_LIST`) with unchanged data, the next unforced run skips them, so **re-run the forced regeneration** until the run log shows no time-budget stop or deferral.
- **Full resets are multi-run jobs.** A `RESET_HASH_HISTORY=true` run uploads what fits and saves those hashes; the following scheduled runs regenerate the groups whose attachments the reset purge removed.
- **Tuning:** the default rate and the publish allowance come from one measured run; they are planning figures, not limits. If the artifact publish step gets faster, raise `UPLOAD_RESERVE_FILES_PER_MINUTE`. The 8-minute publish credit is tied to the 15-minute gap between `timeout-minutes` (180) and `TIME_BUDGET_MINUTES` (165) and must be revisited if either changes. The Python tail after the hash save is not bounded, and the publish step still has no step timeout. Do not raise `TIME_BUDGET_MINUTES` to make one run finish; it must stay below the job's `timeout-minutes` (180).
- **Rollback:** set the repository variable `UPLOAD_RESERVE_FILES_PER_MINUTE` to `0` (repository Settings, Secrets and variables, Actions, Variables). The weekly workflow passes both `UPLOAD_RESERVE_*` repository variables to Python, so this needs no code change and applies from the next run. It turns off both the reserve and the upload deadline (previous behaviour). An unset variable keeps the default; invalid or negative values fall back to the defaults with a warning.
- **Unchanged:** local runs and any run without `TIME_BUDGET_MINUTES`, `run_summary.json`, hashing, grouping and filenames. The workflow file only gains the two pass-through lines for the new repository variables; with neither variable set the code defaults apply.

PR: #464
