---
slug: a843dce-fix-fail-failed-runs-page-over-limit-she
title: "fix: fail failed runs, page over-limit sheets; docs audit (#463) (a843dce)"
authors: [runbook-bot]
tags: [docs, github, other, portal, project, tests, workflows]
date: 2026-12-21T08:32:55.820698+00:00
---

**Branch:** `master` &middot; **Commit:** [`a843dce`](https://github.com/JFlo21/Generate-Weekly-PDFs-DSR-Resiliency/commit/a843dce2b77ed1c585680a4b12331ddc11b35893) &middot; **Pusher:** `JFlo21`
  
[View the workflow run](https://github.com/JFlo21/Generate-Weekly-PDFs-DSR-Resiliency/actions/runs/50761033678).

<!-- truncate -->

## Commits in this push

- [`a843dce`](https://github.com/JFlo21/Generate-Weekly-PDFs-DSR-Resiliency/commit/a843dce) — fix: fail failed runs, page over-limit sheets; docs audit (#463)

## Changed files

### Workflows & CI

- `.github/workflows/weekly-excel-generation.yml`

### GitHub config

- `.github/agents/smartsheet-debugger.agent.md`
- `.github/copilot-instructions.md`
- `.github/instructions/copilot-setup.instructions.md`
- `.github/instructions/copilot-thought-logging.instructions.md`
- `.github/instructions/memory-bank.instructions.md`
- `.github/instructions/subcontractor-pricing-folder-discovery.instructions.md`
- `.github/instructions/taming-copilot.instructions.md`
- `.github/prompts/architecture-analysis.md`

### Tests

- `tests/test_cell_limit_paged_read.py`
- `tests/test_pipeline_memory_shadow.py`
- `tests/test_session_failure_exit_code.py`

### Portal v2 (React)

- `portal-v2/package-lock.json`
- `portal-v2/package.json`

### Docs site

- `website/docs/runbook/operations.md`

### Project docs

- `.claude/agents/billing-audit-analyst.md`
- `.claude/agents/excel-output-verifier.md`
- `.claude/agents/smartsheet-pipeline-debugger.md`
- `.claude/rules/billing-pipeline-guardrails.md`
- `.claude/skills/align-instruction-files/SKILL.md`
- `.claude/skills/force-week-regeneration/SKILL.md`
- `.claude/skills/investigate-price-anomaly/SKILL.md`
- `.claude/skills/run-billing-pipeline-locally/SKILL.md`
- `CLAUDE.md`
- `docs/CHANGELOG_CONTEXT.md`
- `memory-bank/living-ledger.md`
- `replit.md`

### Other

- `pipeline/discovery.py`
- `pipeline/fetch.py`
- `pipeline/foreman_notes.py`
- `pipeline/observability.py`
- `pipeline/orchestrate.py`
- `pipeline/retry.py`
