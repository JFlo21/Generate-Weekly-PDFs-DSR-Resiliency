---
slug: publish-step-time-limit
title: "Supabase publish step now has a time limit (PR #465)"
authors: [operators]
tags: [python, project]
date: 2026-12-21T18:25:00+00:00
---

**Component:** GitHub Actions cron (`.github/workflows/weekly-excel-generation.yml`, `scripts/publish_time_limit.py`). The Python billing pipeline is not changed. **PR:** #465.

<!-- truncate -->

## What changed

- The "Publish artifacts to Supabase" step now has a **time limit equal to what the job has left**: the 180-minute job limit, minus the minutes already used, minus 5 minutes kept for the steps that follow. If less than one minute is left after that, the step is skipped so the later steps keep their time.
- A new first step, "Record job start", records when the job began. "Compute publish time limit" turns that into the limit just before the publish step runs. If no value is produced, the publish step falls back to a 30-minute limit.
- When the publish step does not finish, or is skipped for lack of time, a new step "Note incomplete Supabase publish" writes one warning annotation and a line in the run summary.

## Why

The publish step copies every workbook generated in the run to Supabase Storage and the `artifacts` table, at about 0.44 seconds per file. It runs after Python has exited and had no limit of its own. On a very large run it could reach the job's 180-minute ceiling. GitHub then kills the whole job: the artifact bundles, the summary and the Notion sync are skipped and the run shows as failed, even though the reports were already on Smartsheet.

## How it affects you

- **Ordinary runs:** nothing changes. A typical scheduled run has more than an hour left when publish starts, and publish takes under 10 minutes.
- **If the limit fires or publish is skipped:** the run stays green and the later steps still run. Look for the warning **Supabase publish incomplete** on the run page. Some workbooks from that run are missing from Supabase Storage and the `artifacts` table, so the portal may not list them.
- **What is not affected:** Smartsheet attachments, change-detection hashes, and what the next run regenerates. The publish step is not part of generation.
- **Getting missing copies published:** the publish step only handles workbooks generated in its own run. Regenerate the affected groups (for example with `REGEN_WEEKS` or `RESET_WR_LIST`) to publish them.
- **Changing the job limit:** `JOB_TIMEOUT_MINUTES` in "Compute publish time limit" must equal the job's `timeout-minutes`. Change both in the same PR; a test fails if they differ.
- **Not yet seen on a live run:** the limit has only been exercised in tests. The 5-minute reserve for later steps is an estimate from one run.

PR: #465
