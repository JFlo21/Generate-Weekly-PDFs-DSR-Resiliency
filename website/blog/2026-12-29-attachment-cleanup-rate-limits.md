---
slug: attachment-cleanup-rate-limits
title: "Bulk attachment cleanup and visible Smartsheet rate limits (PR #466)"
authors: [operators]
tags: [python, project]
date: 2026-12-29T22:00:00-06:00
---

**Component:** Python billing pipeline (`pipeline/retry.py`, `pipeline/attachment_listing.py`, `pipeline/cleanup.py`, `pipeline/orchestrate.py`). **PR:** #466.

<!-- truncate -->

## What changed

- **Cleanup lists attachments in bulk.** The end-of-run cleanup and the `RESET_*` purge read each sheet's attachments in one bulk listing instead of one call per row. If a sheet's listing fails, that sheet falls back to one call per row.
- **A rate-limited sheet is left for the next run.** If a sheet's listing still gets a 429 after its waits, the end-of-run cleanup deletes nothing on that sheet and moves on, instead of making up to one more call per row against the same limit. The `RESET_*` purge does the same: it deletes nothing on the sheet, and the run still regenerates every file the reset covers.
- **Each sheet uses its own attachment data.** The target sheet and the subcontractor PPP sheet no longer share it, in the check that skips unchanged files, in the replacement of old files on upload, or in the cleanup. One sheet's files can never decide what happens on the other.
- **A rate limit (429) has one retry policy.** The request waits about 60 seconds and tries again, at most twice, then fails. This covers every 429, including one with an HTML, empty or unreadable reply. Before, two retry layers could send up to 16 requests for one call while the limit was already exceeded.
- **Every 429 is logged and counted.**
- **Same-named duplicates keep the last upload.** Before, the cleanup kept whichever copy Smartsheet listed first.
- **Work on a sheet stops when the limit persists.** If a delete or a single-row lookup in the cleanup or the reset purge still gets a 429 after its waits, that step stops on that sheet.

## Why

The end-of-run cleanup made about 2,100 calls and took 3.7 to 5.8 minutes on every run. A 429 that recovered on the first few retries left no log line, so nobody could tell how often the pipeline hit the limit.

## How it affects you

- **Run log:** look for `🚦`. Each wait logs `Smartsheet rate limit (429): waiting …`, and a request that gives up logs `still limited after …`. The run then logs `Smartsheet rate limits (429) during uploads: N`, and `Smartsheet rate limits (429) this run: N` after the attachment cleanup, with the total for the whole run.
- **`Attachment cleanup skipped for sheet …`** means older copies may stay on that sheet until the next run cleans it. No action is needed unless it repeats on every run.
- **`Remote hash reset skipped for sheet …`** means a `RESET_*` run could not purge the sheet. Each upload still replaces the older file of the same work request, week and variant. With `SUPABASE_HASH_STORE_AUTHORITATIVE` off (production has it on), an old file whose name carries the same data hash is kept and not uploaded again. An old file that matches no current group can stay: the end-of-run cleanup removes duplicates and superseded files, but not a single leftover file. To remove it, run the reset again or delete it by hand.
- **`Stopped removing attachments on sheet …`** means a delete or a single-row lookup was still rate limited after its waits. The cleanup leaves the rest to the next run. After a `RESET_*` purge, the note above about leftover files applies.
- **`Retry-After` is not used for a 429.** The wait is always about 60 seconds, Smartsheet's documented advice, and the SDK's connection no longer sends an extra, unlogged try.
- **A few 429s are normal** and cost about a minute each. A call that fails after two waits follows the existing error handling for that step.
- **New scripts:** build a Smartsheet client that uses the pipeline with `build_smartsheet_client(token)` from `pipeline.retry`, not with `smartsheet.Smartsheet(...)`. Otherwise it gives up on a 429 after about 15 to 20 seconds of waiting, or at once if the reply cannot be read. `backfill_attribution_snapshot.py`, `mem04_experiment.py`, `diagnose_pricing_issues.py` and `analyze_excel_totals.py` use it, and a test fails if code that uses the pipeline builds its own client.
- **Unchanged:** there is no cap on upload speed, no new setting, and cleanup still removes the same kinds of files. `BULK_ATTACHMENT_LISTING_MAX_TOTAL` now also applies to cleanup: a sheet above it uses one call per row.
- **Rollback:** revert the PR. There is no setting to turn it off.

PR: #466
