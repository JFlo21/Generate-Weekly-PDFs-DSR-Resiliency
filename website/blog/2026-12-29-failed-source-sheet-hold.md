---
slug: failed-source-sheet-hold
title: "A failed source sheet holds only its billing files (PR #468)"
authors: [operators]
tags: [python, project]
date: 2026-12-29T21:30:00-06:00
---

**Component:** Python billing pipeline (`pipeline/fetch.py`, `pipeline/discovery.py`, `pipeline/failed_sheet_hold.py`, `pipeline/orchestrate.py`, `pipeline/cleanup.py`). **PR:** #468.

<!-- truncate -->

## What changed

- A source sheet that fails is **tried once more** after all other sheets are done, both in discovery and in the row fetch. This is on top of the existing per-call retries.
- If its rows still cannot be read, the run **holds the billing files that sheet could feed** and generates the rest. A held file is not generated or uploaded, its attachment stays, and its saved hash does not move, so the next run that reads the sheet generates it.
- The held files are the sheet's Work Requests from the last run's saved rows, all weeks and variants. That record is used only when the last run read the whole sheet and saved its rows, the sheet's version has not moved since (checked again after the failure), and the rates, settings and pipeline code are the same. **Otherwise every file that would have been generated is held.**
- `RESET_*` purges are skipped on such a run, and the attachment cleanup leaves the held Work Requests alone.

## Why

A sheet that failed during the row fetch used to be dropped with an error in the log. Files it shared with other sheets were still generated and replaced, without that sheet's rows, and the run ended green.

## How it affects you

- **Run page:** a "Billing files held" warning with the sheet ID and the number of files. The run stays green.
- **Run log:** `held (source sheet failed)` lists each held file.
- **Sentry:** the read error of each failed sheet, one summary with the sheet ID and counts, and a failed cron check-in. A sheet that recovers on the second try sends no error.
- **A sheet that keeps failing** keeps changed files on hold until it is fixed.
- **After a reset or forced run with a failed sheet,** run it again: a held file whose data has not changed is not picked up by itself.
- **Unchanged:** a run whose sheets all read cleanly makes no extra Smartsheet call. A run that cannot read a single billing row still stops red, and now names the failed sheets first. Discovery failures and unreadable over-limit sheets still stop the run.
- **First run after a deploy:** the pipeline code has changed, so a sheet that fails on that run holds every changed file.
- **Rollback:** revert the PR. There is no setting to turn it off.

See [A source sheet failed: held billing files](/docs/runbook/operations#a-source-sheet-failed-held-billing-files).

PR: #468
