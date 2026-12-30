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
- **A rate limit (429) has one retry policy.** The request waits about 60 seconds and tries again, at most twice, then fails. Before, two retry layers could send up to 16 requests for one call while the limit was already exceeded.
- **Every 429 is logged and counted.**
- **Same-named duplicates keep the last upload.** Before, the cleanup kept whichever copy Smartsheet listed first.

## Why

The end-of-run cleanup made about 2,100 calls and took 3.7 to 5.8 minutes on every run. A 429 that recovered on the first few retries left no log line, so nobody could tell how often the pipeline hit the limit.

## How it affects you

- **Run log:** look for `🚦`. Each wait logs `Smartsheet rate limit (429): waiting …`, and a request that gives up logs `still limited after …`. The run then logs `Smartsheet rate limits (429) during uploads: N`, and `Smartsheet rate limits (429) this run: N` after the attachment cleanup, with the total for the whole run.
- **`Attachment cleanup skipped for sheet …`** means older copies may stay on that sheet until the next run cleans it. No action is needed unless it repeats on every run.
- **`Remote hash reset skipped for sheet …`** means a `RESET_*` run could not purge the sheet. Each upload still replaces the older file of the same work request, week and variant. With `SUPABASE_HASH_STORE_AUTHORITATIVE` off (production has it on), an old file whose name carries the same data hash is kept and not uploaded again. An old file that matches no current group can stay: the end-of-run cleanup removes duplicates and superseded files, but not a single leftover file. To remove it, run the reset again or delete it by hand.
- **Only Smartsheet's documented 429 (error code 4003) is waited out and counted.** A 429 without that code gets no wait and no `waiting …` line. The end-of-run cleanup and the reset purge still skip the sheet instead of falling back to one call per row. A 429 with a `Retry-After` header is first retried once by the SDK's own connection after the time in the header, and that extra try is not logged or counted.
- **A few 429s are normal** and cost about a minute each. A call that fails after two waits follows the existing error handling for that step.
- **New scripts:** a Smartsheet client that uses `smartsheet_call_with_retry` must be built with `max_retry_time=RateLimitAwareBackoff()` from `pipeline.retry`. Without it, the SDK's default 30-second limit applies, and it gives up on a 429 after about 15 to 20 seconds of waiting. `backfill_attribution_snapshot.py`, `mem04_experiment.py`, `diagnose_pricing_issues.py` and `analyze_excel_totals.py` already pass it, and a test fails if a client that uses the pipeline is built without it.
- **Unchanged:** there is no cap on upload speed, no new setting, and cleanup still removes the same kinds of files. `BULK_ATTACHMENT_LISTING_MAX_TOTAL` now also applies to cleanup: a sheet above it uses one call per row.
- **Rollback:** revert the PR. There is no setting to turn it off.

PR: #466
