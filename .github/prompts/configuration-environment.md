# Configuration & Environment Prompts

## Operator quick reference (moved from CLAUDE.md on 2026-09-02)

All behavior is controlled by `os.getenv()` with defaults (implemented in `pipeline/config.py`,
re-exported by the `generate_weekly_pdfs.py` facade). Env var NAMES only — never values.

**Required:** `SMARTSHEET_API_TOKEN`.

**Commonly touched:**
- `TARGET_SHEET_ID` (default `5723337641643908`), `AUDIT_SHEET_ID`, `SENTRY_DSN`
- `SKIP_UPLOAD`, `SKIP_CELL_HISTORY`
- `RES_GROUPING_MODE` ∈ {`primary`, `helper`, `both`} (default `both`)
- `HELPER2_ENABLED` (default `'0'`, truthy `1`/`true`/`yes`/`on`) — Phase 14 default-off kill switch
  for the second helping-foreman slot (`Foreman Helping? #2` family). Off = complete no-op, even on a
  sheet with all six Helper #2 columns mapped. Wired into the workflow `env:` block as
  `${{ vars.HELPER2_ENABLED || '0' }}` (`D-14-14-ENABLE`): the repo variable `HELPER2_ENABLED` is the
  on/off switch for scheduled runs — see `website/docs/runbook/foreman-helper-2.md`.
- `AUDIT_MEMORY_ENABLED` (default `'0'`, truthy `1`/`true`/`yes`/`on`) — Phase 13 default-off flag;
  ships dormant. Gates only whether the three WR-scoped findings `audit_billing_changes.py` already
  computes are also persisted into `pipeline_memory.audit_finding` / `audit_finding_event` via
  `pipeline_memory.upsert_audit_findings`. Independent of `RUN_MEMORY_WRITE_ENABLED` and
  `RUN_MEMORY_INCREMENTAL_ENABLED` — none of the three implies another. Fail-open on its own
  `audit_finding_upsert` circuit-breaker op; never changes the audit engine's output, `risk_level`,
  Excel generation, uploads, or exit code — see `website/docs/runbook/operations.md`.
- `TEST_MODE`, `FORCE_GENERATION`, `WR_FILTER` (comma list), `MAX_GROUPS`
- `RESET_HASH_HISTORY=true` for full CI regeneration — forces the `pipeline_memory.group_state`-backed
  change detection to treat every group as changed (D-02 trigger 5)
- `REGEN_WEEKS` (MMDDYY list), `RESET_WR_LIST`, `KEEP_HISTORICAL_WEEKS`
- `EXTENDED_CHANGE_DETECTION`
- Discovery folders: `SUBCONTRACTOR_FOLDER_IDS`, `ORIGINAL_CONTRACT_FOLDER_IDS`, `VAC_CREW_FOLDER_IDS`
  (`pipeline/config.py:309`, `:311`, `:317`); rate tables: `NEW_RATES_CSV`, `OLD_RATES_CSV`, `SUBCONTRACTOR_RATES_CSV`
  (`pipeline/pricing.py:51-87`)
- **Time-budget family (GitHub Actions only):** `TIME_BUDGET_MINUTES` — session graceful-stop budget,
  default `0` (disabled) locally; the weekly workflow sets `165` and must stay strictly below the job's
  `timeout-minutes` (`180`). Schedule and timeout history: `docs/ai/architecture.md` § Runtime.
  The budget covers generation + uploads + the post-upload hash flush (2026-12-21):
  `UPLOAD_RESERVE_FILES_PER_MINUTE` (default `50`) is the combined planning rate for all per-file work
  after generation (upload + hash save + the workflow's "Publish artifacts to Supabase" step), not the
  raw upload speed; one 2026-12-21 run measured ~1.0 s per file (~60/min). `UPLOAD_RESERVE_BASE_MINUTES`
  (default `3`) is fixed slack on top. The group loop stops at `elapsed + base + files / rate >= budget`, files = files generated this run
  (or upload legs, whichever is larger);
  no upload starts after the upload deadline = the time budget minus a hash-save allowance for the
  queued files (0.25 s per file, `pipeline.upload.HASH_SAVE_SECONDS_PER_FILE`) and minus a publish allowance
  for the "Publish artifacts to Supabase" step (`max(0, publish files × 0.5 s − 8 min)`,
  `PUBLISH_SECONDS_PER_FILE` / `PUBLISH_CUSHION_CREDIT_MINUTES`; publish files counted like the reserve
  files; 0 below 960; the credit is coupled to the 180/165 gap; planning figure from one run; the Python
  tail is not bounded; the workflow limits the publish step to the time the job has left,
  `scripts/publish_time_limit.py`) (it is `deferred`: nothing touched, hash
  not advanced; picked up next run only if its data changed or its attachment is missing, so re-run a
  forced regeneration for deferred and unreached groups). `UPLOAD_RESERVE_FILES_PER_MINUTE=0` disables
  both (legacy). Invalid / negative values fall back to the default with a warning. In production both
  are set through repository variables of the same names, which the weekly workflow passes through
  (unset = code default).
- Debug flags: `QUIET_LOGGING`, `PER_CELL_DEBUG_ENABLED`, `FILTER_DIAGNOSTICS`, `FOREMAN_DIAGNOSTICS`,
  `LOG_UNKNOWN_COLUMNS`, `DEBUG_SAMPLE_ROWS`
- Sentry Logs gate: `SENTRY_ENABLE_LOGS` (default `false`). Keep off by default because INFO-path logs
  can embed row PII; the `before_send_log` sanitizer in `pipeline/observability.py` is the
  defense-in-depth backstop.

**Foreman Notes + colour pilot (Phase 15, default-safe: production stays unchanged).** Owner: the Python
billing pipeline (`pipeline/foreman_notes.py`); operator page: `website/docs/runbook/foreman-notes-pilot.md`.
A pilot General Foreman (GF) workbook gains a `Foreman Notes` column I and the Smartsheet fill/font colours
on the Smartsheet-sourced cells; every other workbook is cell-identical to today's.
- `FOREMAN_NOTES_SCOPE` ∈ {`off`, `pilot`, `all`} (default `pilot`; any other value is treated as `off`
  with one WARNING). This is the CONFIGURED scope; the EFFECTIVE scope is resolved as below.
- `FOREMAN_NOTES_PILOT_GFS` — comma-separated General Foreman allowlist, matched case- and
  whitespace-insensitively; a name that itself contains a comma is unsupported. The code default is
  EMPTY (zero pilot groups, fail-closed). The value is set in env / a repository secret and is never
  written into this repository: the operator's local `.env` for the dry run (loaded by the facade's
  `load_dotenv()`, never committed), the GitHub Actions repository secret `FOREMAN_NOTES_PILOT_GFS`
  at rollout (a secret, not a variable, so the names are masked in this public repo's run logs).
- `FOREMAN_NOTES_UPLOAD` (default off; truthy `1`/`true`/`yes`/`on`) — the rollout switch. Pilot output
  reaches the pre-planned pricing sheet only when this is on.
- `FOREMAN_NOTES_GF_WR_COLUMN_ID` / `FOREMAN_NOTES_GF_COLUMN_ID` (defaults `5180541294563204` /
  `2159630534528900`) — the `Work Request #` and `General Foreman` columns of `TARGET_SHEET_ID`. Titles are
  verified at runtime; a mismatch or any read failure means no pilot groups (fail-closed).

*Effective scope (the rule the code applies).* Invalid configured value -> `off`. `FOREMAN_NOTES_UPLOAD`
on -> the configured scope. Otherwise a pilot only renders on a `TEST_MODE` run with every pipeline_memory
write path off; the same `TEST_MODE` run with any of them on falls back to `off` with one WARNING (the
no-persist guard: a dry run can never persist pilot-flavoured fingerprints, markers or hashes, and its
files then look like today's, which is correct, not a bug). The write paths counted are
`SUPABASE_HASH_STORE_WRITE_ENABLED`, `RUN_MEMORY_WRITE_ENABLED` and `AUDIT_MEMORY_ENABLED`.
`SKIP_UPLOAD` alone never renders pilot output. The production cron (no `TEST_MODE`, upload off) is
always `off`.

*Dry run (single recipe).* Export the token in your own shell and put the real pilot GF names in
`FOREMAN_NOTES_PILOT_GFS` in your local `.env`; with it unset there are zero pilot groups. `WR_FILTER` is
honoured only with `TEST_MODE`:

```bash
TEST_MODE=true SKIP_UPLOAD=true WR_FILTER=<pilot WR> RUN_MEMORY_WRITE_ENABLED=0 AUDIT_MEMORY_ENABLED=0 SUPABASE_HASH_STORE_WRITE_ENABLED=0 PYTHONUTF8=1 python generate_weekly_pdfs.py
```

*Rollout and rollback.* Turning `FOREMAN_NOTES_UPLOAD` on in the scheduled cron is a separate, explicitly
approved workflow env change (not part of Phase 15): it passes the `FOREMAN_NOTES_PILOT_GFS`
repository secret (created 2026-10-29) to the job env as `${{ secrets.FOREMAN_NOTES_PILOT_GFS }}`. Enabling re-sends every pilot GF file once (notes-only
edits then re-send; colour-only edits never do) and makes every source sheet take one full validation
(mapping marker `helper2-v1+fn1`). Rollback: `FOREMAN_NOTES_SCOPE=off` (or switch the upload variable
off); the next run re-validates once and pilot files regenerate in today's shape.

**Retired / no-op (Phase 11 Plan 08, INC-05 — setting them has no effect):** `USE_DISCOVERY_CACHE`,
`DISCOVERY_CACHE_TTL_MIN`, `HASH_HISTORY_PATH`, `ATTACHMENT_PREFETCH_MAX_MINUTES`,
`ATTACHMENT_PREFETCH_FUTURE_TIMEOUT_SEC`; `FORCE_REDISCOVERY` still exists on the facade for
runbook/back-compat reasons but is a no-op (the registry-version skip gate, D-11.1-01, decides per sheet
whether validation runs; it cannot be forced from this variable).

**Documented below but not currently consumed by the pipeline (aspirational until wired up):**
`SKIP_FILE_OPERATIONS`, `DRY_RUN_UPLOADS`, `MOCK_SMARTSHEET_UPLOAD`, `DEBUG_MODE`, `CLEANUP_ONLY`,
`SYNTHETIC_WR_COUNT`, `SYNTHETIC_ROW_VARIANCE`, `ENABLE_AUDIT_ANOMALIES` — none of these is read by
`pipeline/*.py`, `generate_weekly_pdfs.py`, or the workflow YAML (gsd-doc-verifier, 2026-09-02).

> **Legacy prompt text below — design intent, not verified truth.** The gsd-doc-verifier pass on
> 2026-09-02 also found: `run_summary.json` is a 24-key Gate 6 golden (not 21); there is no
> `cleanup_only` workflow input ("Basic Operation Controls" is `test_mode` + `force_generation`);
> `AUDIT_SHEET_ID` is not wired as a workflow secret. The quick reference above is the maintained part.

## Environment Variable Deep Dive Prompt
```
You are working with the Generate-Weekly-PDFs-DSR-Resiliency environment configuration system.

CONFIGURATION ARCHITECTURE:
This system uses 30+ environment variables for comprehensive control over a production billing system that processes ~550 rows from 8+ Smartsheet sources. All configuration follows the os.getenv() pattern with sensible defaults.

CORE INTEGRATION VARIABLES:
```bash
# Required for production
SMARTSHEET_API_TOKEN=your_token_here
SENTRY_DSN=https://your_dsn@sentry.io/project

# Optional but recommended  
AUDIT_SHEET_ID=1234567890123456
TARGET_SHEET_ID=5723337641643908  # Default upload destination
```

PERFORMANCE TUNING VARIABLES:
```bash
# Discovery (Phase 11 Plan 08 / INC-05: the local discovery-cache JSON
# file and its TTL are retired — a sheet is fully validated unless its
# live version matches its pipeline_memory.sheet_registry watermark with a
# stored column mapping (D-11.1-01); cross-run sheet identity persists in
# pipeline_memory.sheet_registry instead. USE_DISCOVERY_CACHE and
# DISCOVERY_CACHE_TTL_MIN no longer exist.)
EXTENDED_CHANGE_DETECTION=true    # Include foreman/dept/scope in hash

# Processing Limits
MAX_GROUPS=50                     # Limit work request groups processed
WR_FILTER=WR123,WR456            # Comma-separated WR numbers filter
QUIET_LOGGING=false              # Reduce log verbosity
SKIP_CELL_HISTORY=false          # Skip audit cell history for performance
```

DEBUG & DIAGNOSTICS VARIABLES:
```bash
# Row-Level Debugging
DEBUG_SAMPLE_ROWS=3              # Show detailed mapping for first N rows  
DEBUG_ESSENTIAL_ROWS=5           # Show essential field summary for N rows
PER_CELL_DEBUG_ENABLED=true      # Master switch for per-cell debug output

# Column & Filter Diagnostics  
LOG_UNKNOWN_COLUMNS=true         # Summarize unmapped columns per sheet
UNMAPPED_COLUMN_SAMPLE_LIMIT=5   # Sample values per unmapped column
FILTER_DIAGNOSTICS=false         # Log exclusion reason counts
FOREMAN_DIAGNOSTICS=false        # Log per-WR foreman distributions
```

OPERATIONAL MODE VARIABLES:
```bash
# Core Modes
TEST_MODE=false                  # Use comprehensive synthetic data instead of Smartsheet
FORCE_GENERATION=false           # Ignore hash checking, always regenerate
CLEANUP_ONLY=false               # Only run cleanup, skip generation

# Testing & Development Modes
SKIP_FILE_OPERATIONS=false       # Prevent actual file creation during testing
DRY_RUN_UPLOADS=false           # Simulate upload operations without API calls
MOCK_SMARTSHEET_UPLOAD=false    # Mock attachment upload for testing

# Hash & History Management (Phase 11 Plan 08 / INC-05: the local
# hash-history JSON cache is retired — skip decisions now read
# pipeline_memory.group_state.content_hash. HASH_HISTORY_PATH no
# longer exists.)
HISTORY_SKIP_ENABLED=true        # Allow skipping based on identical hash
ATTACHMENT_REQUIRED_FOR_SKIP=true # Require attachment presence for skip
RESET_HASH_HISTORY=false         # Force full regen (D-02 trigger 5); no local file to delete anymore

# Selective Regeneration
REGEN_WEEKS=081725,082425        # Force regenerate specific week endings
RESET_WR_LIST=WR123,WR456        # Only purge these WR numbers (overrides full reset)
KEEP_HISTORICAL_WEEKS=false      # Preserve attachments for unprocessed weeks

# Billing Audit Risk Controls
PRICE_VARIANCE_IN_RISK=false     # Count legacy price-variance anomalies toward
                                 # audit risk_level. Demoted to report-only
                                 # 2026-08-14 (575 structural false flags pinned
                                 # risk HIGH; see living-ledger). Set true to
                                 # restore legacy escalation. Dispatch-time
                                 # override: advanced_options
                                 # price_variance_in_risk:true

# Advanced Testing Controls
SYNTHETIC_WR_COUNT=8             # Number of Work Requests to generate in TEST_MODE
SYNTHETIC_ROW_VARIANCE=15        # Row count variation per WR in synthetic data
ENABLE_AUDIT_ANOMALIES=true      # Include known pricing anomalies in synthetic data
```

RUN-MEMORY INCREMENTAL READ VARIABLES (Phase 11, INC-01):
```bash
# Frequent-run delta-read gate -- default OFF, ship dormant (mirrors the
# RUN_MEMORY_WRITE_* flag-family pattern). Even when set, incremental mode
# is only reachable when EXECUTION_TYPE=production_frequent -- weekend /
# weekly-deep / manual dispatches stay a full read regardless of this flag.
RUN_MEMORY_INCREMENTAL_ENABLED=false

# Fixed overlap (minutes) applied ONLY when building the delta-read
# rows_modified_since query filter (last_read_at - SAFETY_WINDOW_MINUTES).
# NEVER subtracted at persist time -- sheet_registry.last_read_at always
# stores the capture-time instant taken immediately before the read is
# issued.
SAFETY_WINDOW_MINUTES=15
```

SHADOW-INCREMENTAL PARITY PROOF VARIABLES (Phase 11, INC-04):
```bash
# Sub-budget for the shadow-incremental parity block (pipeline/parity.py)
# -- runs ONLY while RUN_MEMORY_WRITE_ENABLED is on AND
# RUN_MEMORY_INCREMENTAL_ENABLED is off (mirrors the RUN_MEMORY_WRITE_*
# sub-budget pattern). Bounds the D-08 per-sheet delta-probe loop so a
# slow Supabase/Smartsheet response can never push the run past
# TIME_BUDGET_MINUTES. The whole block is skipped entirely (never a
# partial start) when the remaining session budget would leave less than
# this many minutes plus RUN_MEMORY_SHADOW_GENERATION_HEADROOM_MIN.
# The weekly workflow sets 25: at 10 only 56 of 121 sheets were probed on
# run #2801 (~11 s/sheet incl. Smartsheet 5xx retries), which makes the
# read verdict `skipped` and blocks a parity `pass`.
RUN_MEMORY_SHADOW_MAX_MINUTES=10

# Per-call ceiling (seconds) so one stuck delta-probe call cannot itself
# consume the whole RUN_MEMORY_SHADOW_MAX_MINUTES sub-budget. A sheet
# whose probe exceeds this is reported as NOT COMPARED, never as
# compared-and-clean.
RUN_MEMORY_SHADOW_RPC_TIMEOUT_SEC=45

# Pre-flight reserve (minutes) left for the group/Excel-generation phases
# still to run after the shadow block.
RUN_MEMORY_SHADOW_GENERATION_HEADROOM_MIN=2
```

The shadow computes and compares only -- it never alters what a run
generates, uploads, or deletes. Its verdict (`pass` / `fail` / `skipped`)
and details are persisted in `pipeline_memory.run_ledger.notes` as
`parity_verdict` / `parity_details` -- never in `run_summary.json` (the
frozen 21-key contract, Gate 6). A comparison that could not fully execute
(zero groups compared, zero sheets probed, insufficient session budget,
an unexpected exception) is `skipped` with a reason, NEVER a vacuous
`pass`; a `fail` is logged loudly to Sentry but never acted on by the run.

NOTE -- two different "mode" values, do not confuse them: `run_summary.json`'s
`mode` key reports `TEST` vs `PRODUCTION` (unrelated to this feature, and
frozen -- Gate 6). `pipeline_memory.run_ledger.mode` (a Supabase column, not
a `run_summary.json` key) reports `incremental` vs `full` -- whether THIS
run's frequent read was a delta read or a full read, plus
`notes.fallback_reason` when it fell back to full. Operators and dashboards
tracking incremental-read health must read the Supabase column, never the
JSON key.

GITHUB ACTIONS CONSOLIDATION PATTERN:
Due to GitHub's 10-input limit, complex configurations use the advanced_options pattern:
```yaml
# In workflow_dispatch input
advanced_options: max_groups:50,regen_weeks:081725;082425,reset_wr_list:WR123;WR456

# Parsed in workflow with bash commands:
OPTIONS="${{ github.event.inputs.advanced_options }}"
for option in $(echo $OPTIONS | tr ',' '\n'); do
  key=$(echo $option | cut -d':' -f1)  
  value=$(echo $option | cut -d':' -f2-)
  case $key in
    max_groups) echo "MAX_GROUPS=$value" >> $GITHUB_ENV ;;
    regen_weeks) echo "REGEN_WEEKS=$(echo $value | tr ';' ',')" >> $GITHUB_ENV ;;
  esac
done
```

CONFIGURATION VALIDATION PATTERNS:
```python
# Boolean parsing with multiple formats
EXTENDED_CHANGE_DETECTION = os.getenv('EXTENDED_CHANGE_DETECTION','1').lower() in ('1','true','yes')

# Integer with validation  
MAX_GROUPS = int(os.getenv('MAX_GROUPS','0') or 0)

# List parsing with cleanup
WR_FILTER = [w.strip() for w in os.getenv('WR_FILTER','').split(',') if w.strip()]

# Path validation (security)
def _validate_path_in_output_folder(env_path, default_path):
    if env_path:
        norm_path = os.path.normpath(os.path.abspath(os.path.join(OUTPUT_FOLDER, env_path)))
        output_folder_abs = os.path.normpath(os.path.abspath(OUTPUT_FOLDER))
        if norm_path.startswith(output_folder_abs):
            return norm_path
        else:
            logging.warning(f"Path must be within {OUTPUT_FOLDER}, using default")
    return default_path
```

When working with this configuration system, always provide sensible defaults, use the established parsing patterns, and document the business impact of each variable. The system is designed for operational flexibility while maintaining security and performance.
```

## GitHub Actions Integration Prompt
```
You are configuring GitHub Actions integration for the Generate-Weekly-PDFs-DSR-Resiliency billing system.

WORKFLOW ARCHITECTURE:
The system runs on a production schedule processing ~550 billing rows with comprehensive monitoring and error handling. GitHub Actions provides both scheduled execution and manual control.

SCHEDULING PATTERN:
```yaml
on:
  schedule:
    # Weekdays: Every 2 hours during business
    - cron: '0 13,15,17,19,21,23,1 * * 1-5'
    # Weekends: Reduced frequency  
    - cron: '0 15,19,23 * * 0,6'
    # Weekly comprehensive: Monday 11PM
    - cron: '0 5 * * 1'
  workflow_dispatch:
    # Manual triggers with 10-input limit
```

GITHUB'S 10-INPUT LIMIT SOLUTION:
The original design had 23+ individual controls, but GitHub limits workflow_dispatch to 10 inputs maximum. Solution: consolidate related controls and use advanced parsing.

CONSOLIDATED INPUT DESIGN:
```yaml
workflow_dispatch:
  inputs:
    # Basic Operations (3 inputs)
    test_mode: { description: 'Test mode', type: choice, options: ['false','true'] }
    force_generation: { description: 'Force generation', type: choice, options: ['false','true'] } 
    cleanup_only: { description: 'Cleanup only', type: choice, options: ['false','true'] }
    
    # Debug & Logging (2 inputs)  
    debug_mode: { description: 'Enable debug logging', type: choice, options: ['false','true'] }
    quiet_logging: { description: 'Quiet logging', type: choice, options: ['false','true'] }
    
    # Performance (2 inputs)
    use_discovery_cache: { description: 'Use discovery cache', type: choice, options: ['true','false'] }
    extended_change_detection: { description: 'Extended change detection', type: choice, options: ['true','false'] }
    
    # Reset & Filters (3 inputs)
    reset_hash_history: { description: 'Reset hash history', type: choice, options: ['false','true'] }
    wr_filter: { description: 'WR filter (comma-separated)', type: string }
    advanced_options: { description: 'Advanced: max_groups:X,regen_weeks:MMDDYY1;MMDDYY2', type: string }
```

ADVANCED OPTIONS PARSING LOGIC:
```bash
# Parse advanced_options format: max_groups:X,regen_weeks:MMDDYY1;MMDDYY2,reset_wr_list:WR1;WR2
- name: Parse advanced options
  if: github.event.inputs.advanced_options != ''
  run: |
    echo "Parsing: ${{ github.event.inputs.advanced_options }}"
    OPTIONS="${{ github.event.inputs.advanced_options }}"
    for option in $(echo $OPTIONS | tr ',' '\n'); do
      key=$(echo $option | cut -d':' -f1)
      value=$(echo $option | cut -d':' -f2-)
      case $key in
        max_groups) echo "MAX_GROUPS=$value" >> $GITHUB_ENV ;;
        regen_weeks) echo "REGEN_WEEKS=$(echo $value | tr ';' ',')" >> $GITHUB_ENV ;;
        reset_wr_list) echo "RESET_WR_LIST=$(echo $value | tr ';' ',')" >> $GITHUB_ENV ;;
      esac
    done
```

CONSOLIDATED DEBUG MODE MAPPING:
Instead of separate debug flags, debug_mode controls multiple variables:
```yaml
# Single debug_mode input controls these environment variables:
PER_CELL_DEBUG_ENABLED: ${{ github.event.inputs.debug_mode || 'false' }}
LOG_UNKNOWN_COLUMNS: ${{ github.event.inputs.debug_mode || 'false' }}  
FILTER_DIAGNOSTICS: ${{ github.event.inputs.debug_mode || 'false' }}
FOREMAN_DIAGNOSTICS: ${{ github.event.inputs.debug_mode || 'false' }}
```

SECRETS MANAGEMENT:
```yaml
env:
  # Required secrets (set in repository settings)
  SMARTSHEET_API_TOKEN: ${{ secrets.SMARTSHEET_API_TOKEN }}
  SENTRY_DSN: ${{ secrets.SENTRY_DSN }}
  
  # Optional secrets
  AUDIT_SHEET_ID: ${{ secrets.AUDIT_SHEET_ID }}
  
  # Production context
  ENVIRONMENT: production
  RELEASE: ${{ github.sha }}
  EXECUTION_TYPE: ${{ steps.exec.outputs.execution_type }}
```

EXECUTION TYPE DETECTION:
```bash
- name: Determine execution type
  id: exec  
  run: |
    day=$(TZ=America/Chicago date +%w)
    hour=$(TZ=America/Chicago date +%H)
    if [ "${{ github.event_name }}" = "workflow_dispatch" ]; then 
      t=manual
    elif [ $day -ge 1 ] && [ $day -le 5 ]; then 
      t=production_frequent  
    elif [ $day -eq 0 ] || [ $day -eq 6 ]; then 
      t=weekend_maintenance
    else 
      t=scheduled
    fi
    # Weekly deep run: classify by cron identity, not wall-clock time.
    # GitHub can delay the '0 5 * * 1' run past the expected Central
    # hour; github.event.schedule carries the exact cron that fired and
    # is empty on workflow_dispatch, so manual runs stay 'manual'.
    if [ "${{ github.event.schedule }}" = "0 5 * * 1" ]; then
      t=weekly_comprehensive
    fi
    echo "execution_type=$t" >> $GITHUB_OUTPUT
```

WORKFLOW STEP ORGANIZATION:
1. **Execution Type Detection** - Determines run context (manual/scheduled/comprehensive)
2. **Advanced Options Parsing** - Handles complex configuration from single input  
3. **Environment Setup** - Maps all inputs to environment variables
4. **Cleanup Phase** - Optional cleanup-only mode
5. **Generation Phase** - Main Excel generation with full configuration
6. **Error Handling** - Comprehensive logging and Sentry integration

When working with this workflow, remember the 10-input constraint requires creative consolidation. Use the advanced_options pattern for complex configurations and ensure backward compatibility with scheduled runs that don't provide manual inputs.
```