"""pipeline.config -- environment parsing, derived constants, regex compile.

All import-time environment parsing for the billing engine lives here:
the ~60 ``os.getenv``-derived module constants, the four pre-compiled
sanitization regexes, the sheet/folder-ID parsers, the daemon thread-pool
executor, and the conditional RATE_CUTOFF_DATE / AEP-cutoff / hash-history
blocks.

Relocated verbatim from ``generate_weekly_pdfs.py`` (Phase 09 Wave 1, D-05
relocation-only). The dotenv environment load is intentionally NOT performed
here -- it stays in the facade body so the environment is populated before
this module is imported (D-04). This module imports ONLY the standard library
and never another ``pipeline`` module (D-04 import-cycle rule).
"""

import os
import datetime
import re
import logging
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
import concurrent.futures.thread as _cf_thread


# PERFORMANCE: pre-compiled regex patterns (relocated from facade L85-88)
_RE_SANITIZE_IDENTIFIER = re.compile(r'[^\w\-@.]')
_RE_SANITIZE_HELPER_NAME = re.compile(r'[^\w\-]')
_RE_EXTRACT_NUMBERS = re.compile(r'[^0-9.\-]')
_RE_ISO_DATE_PREFIX = re.compile(r'^\d{4}-\d{2}-\d{2}')

# Performance and compatibility settings
GITHUB_ACTIONS_MODE = os.getenv('GITHUB_ACTIONS') == 'true'
SKIP_CELL_HISTORY = os.getenv('SKIP_CELL_HISTORY', 'false').lower() == 'true'

# Resiliency grouping mode: controls which Excel variants to generate
# - "primary": Standard WR-based grouping (one Excel per WR/Week)
# - "helper": Helper-based grouping (one Excel per WR/Week/Helper)
# - "both": Generate both primary and helper variants (DEFAULT - always creates primary + helper when helper criteria met)
RES_GROUPING_MODE = os.getenv('RES_GROUPING_MODE', 'both').lower()
if RES_GROUPING_MODE not in ('primary', 'helper', 'both'):
    logging.warning(f"⚠️ Invalid RES_GROUPING_MODE '{RES_GROUPING_MODE}'; defaulting to 'both'")
    RES_GROUPING_MODE = 'both'

# Phase 14 (Foreman Helper #2, D-14-12): default-OFF kill switch for the
# second independently identifiable helping-foreman slot. RES_GROUPING_MODE
# above stays the SHARED grouping-mode switch for both Helper #1 and
# Helper #2 -- this flag only gates whether the Helper #2 path is inert.
HELPER2_ENABLED = os.getenv(
    'HELPER2_ENABLED', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Activity log-based foreman assignment has been removed - we now use helper column logic only

# Phase 15 (Foreman Notes + Smartsheet colour carry-over, GF pilot;
# D-15-01/02/03):
# FOREMAN_NOTES_SCOPE is the CONFIGURED scope (off | pilot | all). It is
# validated and
# resolved to the EFFECTIVE scope in
# pipeline.foreman_notes.compute_effective_scope, so
# a production cron run (TEST_MODE unset, FOREMAN_NOTES_UPLOAD unset) stays
# 'off'.
FOREMAN_NOTES_SCOPE = os.getenv('FOREMAN_NOTES_SCOPE', 'pilot').strip().lower()
# D-15-04: comma-separated General Foreman allowlist. The code default is EMPTY
# (zero pilot groups, fail-closed). Real names live only in a local .env or the
# GitHub Actions repository SECRET of the same name (masked in run logs; never
# a repository variable) -- never in this public repository.
FOREMAN_NOTES_PILOT_GFS = os.getenv('FOREMAN_NOTES_PILOT_GFS', '')
# Rollout switch: a publishing run (this on) resolves to the configured scope.
FOREMAN_NOTES_UPLOAD = os.getenv(
    'FOREMAN_NOTES_UPLOAD', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Skip Smartsheet uploads for local testing (files still saved to OUTPUT_FOLDER)
SKIP_UPLOAD = os.getenv('SKIP_UPLOAD', 'false').lower() == 'true'

# Owner-approved reporting corrections (pipeline/reporting_corrections.py).
# Path to a private JSON file; unset/blank = feature off (byte-identical
# behaviour). Runbook: website/docs/runbook/reporting-corrections.md.
REPORTING_CORRECTIONS_FILE = (
    os.getenv('REPORTING_CORRECTIONS_FILE', '').strip() or None
)

# --- CORE CONFIGURATION ---
API_TOKEN = os.getenv("SMARTSHEET_API_TOKEN")
# TARGET / AUDIT SHEET CONFIGURATION
# TARGET_SHEET_ID: destination for generated weekly Excel report attachments
# AUDIT_SHEET_ID (or legacy BILLING_AUDIT_SHEET_ID): destination for audit rows / stats ONLY
_target_sheet_id_env = os.getenv("TARGET_SHEET_ID")
AUDIT_SHEET_ID = os.getenv("AUDIT_SHEET_ID") or os.getenv("BILLING_AUDIT_SHEET_ID")

def _coerce_sheet_id(raw_value, default=None):
    if not raw_value:
        return default
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        logging.warning(f"⚠️ Invalid sheet id value provided: {raw_value}; using default {default}")
        return default

TARGET_SHEET_ID = _coerce_sheet_id(_target_sheet_id_env, 5723337641643908)
# Phase 15 (D-15-04): target-sheet columns the General Foreman lookup reads.
# Verified by title ('Work Request #' / 'General Foreman') at load time.
FOREMAN_NOTES_GF_WR_COLUMN_ID = _coerce_sheet_id(
    os.getenv('FOREMAN_NOTES_GF_WR_COLUMN_ID'), 5180541294563204
)
FOREMAN_NOTES_GF_COLUMN_ID = _coerce_sheet_id(
    os.getenv('FOREMAN_NOTES_GF_COLUMN_ID'), 2159630534528900
)
_audit_sheet_id_int = _coerce_sheet_id(AUDIT_SHEET_ID) if AUDIT_SHEET_ID else None

if _target_sheet_id_env:
    logging.info(f"🎯 Using target sheet id: {TARGET_SHEET_ID} (from env TARGET_SHEET_ID)")
else:
    logging.info(f"🎯 Using default target sheet id: {TARGET_SHEET_ID}")

if _audit_sheet_id_int:
    logging.info(f"🧾 Audit sheet configured: {_audit_sheet_id_int}")
else:
    logging.info("🧾 Audit sheet not configured (set AUDIT_SHEET_ID to enable detailed audit logging to Smartsheet)")

# Export AUDIT_SHEET_ID into env-compatible form for BillingAudit (which reads os.getenv inside its module)
if _audit_sheet_id_int and not os.getenv("AUDIT_SHEET_ID"):
    os.environ["AUDIT_SHEET_ID"] = str(_audit_sheet_id_int)

# TARGET_WR_COLUMN_ID removed (unused)
LOGO_PATH = "LinetecServices_Logo.png"
OUTPUT_FOLDER = "generated_docs"
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

# Optional performance/test tuning via environment (must come AFTER OUTPUT_FOLDER defined)
WR_FILTER = [w.strip() for w in os.getenv('WR_FILTER','').split(',') if w.strip()]
EXCLUDE_WRS = [w.strip() for w in os.getenv('EXCLUDE_WRS','').split(',') if w.strip()]  # Work Requests to EXCLUDE from generation
MAX_GROUPS = int(os.getenv('MAX_GROUPS','0') or 0)
QUIET_LOGGING = os.getenv('QUIET_LOGGING','0').lower() in ('1','true','yes')

# Parallel execution: number of ThreadPoolExecutor workers for concurrent Smartsheet API calls
# Smartsheet rate limit is 300 req/min (~5/sec). 8 I/O-bound workers stays safely under the limit
# because each request blocks ~200ms on network I/O; the SDK auto-retries on 429 with backoff.
PARALLEL_WORKERS = int(os.getenv('PARALLEL_WORKERS', '8') or 8)
PARALLEL_WORKERS_DISCOVERY = int(os.getenv('PARALLEL_WORKERS_DISCOVERY', '8') or 8)

# Graceful time budget (minutes). When set and running in GitHub Actions,
# the budget covers generation + the parallel upload phase + the
# post-upload hash flush: the group loop stops early enough to leave an
# upload reserve (UPLOAD_RESERVE_* below) and no upload STARTS after the
# upload deadline (this budget minus a hash-save allowance for the queued
# files and a publish allowance for the post-Python artifact publish
# step; late tasks are 'deferred': nothing touched, hash not
# advanced). This prevents the Actions runner from hard-killing the
# job mid-upload and losing the hash flush and cache/artifact saves.
# Set to 0 to disable. The weekly workflow sets this to 165 (2h45m) with a matching
# timeout-minutes: 180 on the runner (15min cushion for cache/artifact save steps).
TIME_BUDGET_MINUTES = int(os.getenv('TIME_BUDGET_MINUTES', '0') or 0)


def _parse_nonneg_float(raw: str | None, default: float, name: str) -> float:
    """Parse an env value that must be a finite number ``>= 0``.

    Blank/unset returns *default* silently; anything else that is not a
    finite non-negative number (``abc``, ``-3``, ``inf``, ``nan``) falls
    back to *default* with a WARNING instead of crashing import.
    """
    if raw is None or raw.strip() == '':
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float('nan')
    if not (value == value and 0.0 <= value < float('inf')):
        logging.warning(
            f"⚠️ {name}={raw!r} is not a finite number >= 0; "
            f"using the default {default}"
        )
        return default
    return value


# Upload reserve for the TIME_BUDGET_MINUTES family (2026-12-21, full-reset
# run hard-killed mid-upload). While TIME_BUDGET_MINUTES is set and running
# in GitHub Actions, the group loop stops once
#   elapsed + BASE + files / FILES_PER_MINUTE >= TIME_BUDGET_MINUTES
# where files = max(workbooks generated this run, upload legs queued) --
# a workbook with no upload task (no-target-row gate failing open) is
# still published by the workflow post-step (no reserve while there are
# no files), and the upload phase starts no
# upload after the upload deadline = session start + TIME_BUDGET_MINUTES
# minus a hash-save allowance for the queued files (0.25 s per file,
# pipeline.upload.HASH_SAVE_SECONDS_PER_FILE) and a publish allowance
# for the workbooks the "Publish artifacts to Supabase" post-step will
# process (0.5 s per file beyond an 8-minute credit,
# pipeline.upload.PUBLISH_SECONDS_PER_FILE /
# PUBLISH_CUSHION_CREDIT_MINUTES; 0 below 960 files; the credit is
# coupled to the 180/165 runner gap) ('deferred': nothing
# touched, hash not advanced; the group is picked up next run only if its
# data changed or its attachment is missing, so a forced regeneration must
# be re-run for deferred and never-reached groups).
# FILES_PER_MINUTE is the combined PLANNING rate for all per-file work that
# follows generation -- upload + hash save + the workflow's "Publish
# artifacts to Supabase" post-step (same 180-minute job) -- not the raw
# upload speed. Measured on ONE run (2026-12-21 scheduled production run):
# upload 1,216 files / 507.8 s with 8 workers (~144/min); hash-store flush
# 1,198 sequential upserts / ~171 s (~0.14 s per group; the group_state
# flush is one bulk upsert); artifact publish 1,197 files / 8m49s (~0.44 s
# per file). Combined ~1.0 s per file (~60/min); the default 50 sits
# deliberately below it. Raise it if the publish step gets faster.
# BASE is fixed slack on top of the per-file rate. The fixed tail after the
# flush (sheet cleanup, ledger finish, small post-steps, ~6-7 min) is
# covered by the 15-minute runner cushion. Residual bound: uploads already
# in flight at the deadline still finish (at most PARALLEL_WORKERS, each
# bounded by the retry wrapper's 90 s backoff ceiling plus call time; a
# hung socket is not bounded -- the client has no HTTP timeout). That
# tail plus any hash-flush overrun lands in the 15-minute runner cushion.
# Known limits: the publish allowance is a planning figure from one run,
# and the Python tail is bounded by nothing. The publish step is limited
# by the workflow to the time the job has left ("Compute publish time
# limit", scripts/publish_time_limit.py), so it cannot hard-kill the job.
# UPLOAD_RESERVE_FILES_PER_MINUTE=0 is the single rollback switch: it
# disables BOTH the reserve and the upload deadline (exact legacy
# behaviour).
UPLOAD_RESERVE_FILES_PER_MINUTE = _parse_nonneg_float(
    os.getenv('UPLOAD_RESERVE_FILES_PER_MINUTE'), 50.0,
    'UPLOAD_RESERVE_FILES_PER_MINUTE',
)
UPLOAD_RESERVE_BASE_MINUTES = _parse_nonneg_float(
    os.getenv('UPLOAD_RESERVE_BASE_MINUTES'), 3.0,
    'UPLOAD_RESERVE_BASE_MINUTES',
)

# RETIRED (Phase 11 Plan 08, INC-05, CONTEXT.md D-12): the bulk
# attachment pre-fetch phase and its three sub-budget constants
# (ATTACHMENT_PREFETCH_MAX_MINUTES, _FUTURE_TIMEOUT_SEC,
# _GENERATION_HEADROOM_MIN) were removed once pipeline_memory.group_state
# proved it could supply attachment identity in place of a bulk Smartsheet
# pre-fetch. Setting any of these env vars today has no effect — nothing
# imports them. Attachment identity now resolves via
# pipeline_memory.reader.get_group_state_attachments_by_wr(), with every
# consumer falling back to the existing per-row on-demand
# `list_row_attachments` lookup in pipeline/cleanup.py
# (_has_existing_week_attachment / delete_old_excel_attachments) on any
# miss.

# Snapshot-date drift audit (quick task 260812-jqx) -- defence-in-depth
# backstop for the Smartsheet "record Snapshot Date" automation firing on
# ANY completed-row change and silently drifting an already-billed unit
# into the current billing week (living-ledger [2026-08-12 13:40]).
# ``pipeline/snapshot_drift.py`` re-reads each of these via ``os.getenv``
# at call time (not from the frozen constants below) so tests can toggle
# them per-case without reloading this module -- mirrors the
# ``RATE_SANITY_AUDIT_ENABLED`` pattern in ``audit_billing_changes.py``.
# These module-level constants exist for documentation/discoverability,
# matching the TIME_BUDGET_MINUTES family's convention.
# IN-03 cross-pin: each default below is duplicated at its
# ``pipeline/snapshot_drift.py`` call site (env-var helpers section) --
# change BOTH sides together or they silently diverge.
#
# Detection + Supabase shadow-logging kill switch. Defaults ON: the
# audit is report-only and additive (D-08).
SNAPSHOT_DRIFT_AUDIT_ENABLED = (
    os.getenv('SNAPSHOT_DRIFT_AUDIT_ENABLED', 'true').lower() == 'true'
)
# Hold-prior-week gating kill switch. Its OWN switch, separate from
# detection, and defaults OFF -- the gate is opt-in until a live run
# proves the classifier against a known-drifted row (D-08, RESEARCH
# caveat 3).
SNAPSHOT_DRIFT_HOLD_ENABLED = (
    os.getenv('SNAPSHOT_DRIFT_HOLD_ENABLED', 'false').lower() == 'true'
)
# Per-run cap on cell-history classification (D-04): only week-movers
# are ever classified, and only up to this many per run.
SNAPSHOT_DRIFT_MAX_ROWS = int(os.getenv('SNAPSHOT_DRIFT_MAX_ROWS', '40') or 40)
# Self-pacing sleep (seconds) between cell-history calls (D-04,
# RESEARCH caveat 2) -- the SDK's own retry budget will not ride out a
# sustained cell-history throttle.
SNAPSHOT_DRIFT_PACE_SEC = float(os.getenv('SNAPSHOT_DRIFT_PACE_SEC', '2.0') or 2.0)
# Phase sub-budget (minutes) AND the pre-flight threshold: when
# TIME_BUDGET_MINUTES is set and running in GitHub Actions, remaining
# session budget below this many minutes skips classification entirely
# -- every candidate degrades to 'unclassified' (D-10).
SNAPSHOT_DRIFT_MAX_MINUTES = float(
    os.getenv('SNAPSHOT_DRIFT_MAX_MINUTES', '5') or 5
)
# The literal ``modified_by`` email the classifier treats as the
# Smartsheet automation identity (D-05). Configurable so assumption A4
# can be corrected by an operator via environment instead of a code
# change.
SNAPSHOT_DRIFT_AUTOMATION_EMAIL = os.getenv(
    'SNAPSHOT_DRIFT_AUTOMATION_EMAIL', 'automation@smartsheet.com'
)
# +/- window (minutes) used to correlate a Units Completed? edit with
# the newest automation-identity Snapshot Date write (D-05). Widened
# from a hardcoded 2 minutes to 15 after live cell-history evidence
# (2026-08-12) showed the automation BATCHES writes -- legitimate
# stamps landed 3m50s-4m22s after their Units Completed? check.
SNAPSHOT_DRIFT_UNITS_WINDOW_MINUTES = float(
    os.getenv('SNAPSHOT_DRIFT_UNITS_WINDOW_MINUTES', '15') or 15
)


class _DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor whose workers are daemonized so stuck I/O
    cannot hold the interpreter open past ``main()`` return.

    Three things can block process exit for a non-daemon worker:
    1. ``concurrent.futures.thread._python_exit`` (registered via
       ``threading._register_atexit``) joins every worker still in
       ``_threads_queues``.
    2. ``threading._shutdown`` joins every lock in
       ``_shutdown_locks`` — non-daemon threads add their tstate
       lock to this set at startup.
    3. The executor's ``shutdown(wait=True)`` joins all workers.

    This subclass addresses (2) by setting ``daemon=True`` at thread
    creation (``_set_tstate_lock`` only adds to ``_shutdown_locks``
    when ``not self.daemon``). Callers abandoning a stall must still
    call ``shutdown(wait=False, cancel_futures=True)`` (addresses 3)
    and then ``detach()`` (addresses 1 — INC-06: without the pop,
    ``_python_exit`` joined stuck probe workers for 42 minutes on
    run 33579406295 and the job crossed the 180-min runner ceiling).

    **Safety invariant — use this ONLY when the worker's work is
    discardable.** The shadow-parity delta probes (Phase 11 D-07)
    only compare and report, so abandoning a mid-flight HTTP worker
    is safe; the OS reclaims the socket. Do NOT use this executor
    for workers that produce
    results the main flow depends on (generation, upload,
    ``hash_history.save``) — the atexit join is what guarantees
    those side effects are flushed before exit.

    Re-implements upstream's private ``_adjust_thread_count`` to
    flip ``daemon=True``. Pinned to the Python 3.11 / 3.12 shape;
    falls back to the superclass (non-daemon workers, atexit hang
    returns) if a future Python rearranges the private helpers.
    """

    def _adjust_thread_count(self):
        if not hasattr(_cf_thread, '_worker') or not hasattr(_cf_thread, '_threads_queues'):
            return super()._adjust_thread_count()
        if self._idle_semaphore.acquire(timeout=0):
            return

        def _weakref_cb(_, q=self._work_queue):
            q.put(None)  # type: ignore[arg-type]  # sentinel signals worker shutdown (matches CPython internals)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = '%s_%d' % (self._thread_name_prefix or self, num_threads)
            t = threading.Thread(
                name=thread_name,
                target=_cf_thread._worker,
                args=(weakref.ref(self, _weakref_cb),
                      self._work_queue,
                      getattr(self, '_initializer', None),
                      getattr(self, '_initargs', ())),
                daemon=True,
            )
            t.start()
            self._threads.add(t)  # type: ignore[attr-defined]  # CPython exposes _threads as a mutable set despite AbstractSet typing
            _cf_thread._threads_queues[t] = self._work_queue  # type: ignore[index]  # CPython internals expose this as a mutable dict despite Mapping typing

    def detach(self) -> int:
        """Drop this executor's workers from the atexit join registry.

        ``shutdown(wait=False, cancel_futures=True)`` stops feeding
        the workers but leaves each of them registered in
        ``concurrent.futures.thread._threads_queues``, so a worker
        stuck in a socket read is still joined by ``_python_exit`` at
        interpreter exit (INC-06). Call this after the abandon
        ``shutdown()``; the daemon flag then lets the interpreter exit
        without waiting for the stuck I/O. Idempotent and safe before
        any worker has started. Returns the number of workers removed.

        Only daemon threads are removed: if the fallback path above
        ever produced non-daemon workers, popping them would report a
        detach while ``threading._shutdown``'s lock join still waited
        for them — the exact hang this exists to prevent.
        """
        queues = getattr(_cf_thread, '_threads_queues', None)
        if queues is None:
            return 0
        detached = 0
        for t in list(self._threads):
            if t.daemon and queues.pop(t, None) is not None:
                detached += 1
        return detached


# Phase 11 Plan 08 (INC-05, D-12): USE_DISCOVERY_CACHE, DISCOVERY_CACHE_TTL_MIN,
# DISCOVERY_CACHE_PATH and DISCOVERY_CACHE_VERSION are retired — discover_source_sheets()
# now validates every candidate sheet unconditionally every run and no longer reads or
# writes the local discovery-cache JSON file. Cross-run sheet identity now lives solely
# in pipeline_memory.sheet_registry (see pipeline/discovery.py, pipeline/orchestrate.py).
# FORCE_REDISCOVERY is kept for operator-runbook / backward-compat reasons but is a
# no-op — there is no cache left for it to bypass.
FORCE_REDISCOVERY = os.getenv('FORCE_REDISCOVERY','false').lower() in ('1','true','yes')

# Verbose debug tunables
DEBUG_SAMPLE_ROWS = int(os.getenv('DEBUG_SAMPLE_ROWS','3') or 3)  # How many initial rows (across all sheets) to show full per-cell mapping
DEBUG_ESSENTIAL_ROWS = int(os.getenv('DEBUG_ESSENTIAL_ROWS','5') or 5)  # How many initial rows to log essential field summary
LOG_UNKNOWN_COLUMNS = os.getenv('LOG_UNKNOWN_COLUMNS','1').lower() in ('1','true','yes')  # Summarize unmapped columns once per sheet
PER_CELL_DEBUG_ENABLED = os.getenv('PER_CELL_DEBUG_ENABLED','1').lower() in ('1','true','yes')  # Master switch
UNMAPPED_COLUMN_SAMPLE_LIMIT = int(os.getenv('UNMAPPED_COLUMN_SAMPLE_LIMIT','5') or 5)  # Sample values per unmapped column in summary
# Extended change detection (default ON). When enabled, the data hash used to detect
# whether an Excel needs regeneration will include additional business fields such as
# current foreman, dept numbers, scope id, aggregated totals, unique dept list, and row count.
EXTENDED_CHANGE_DETECTION = os.getenv('EXTENDED_CHANGE_DETECTION','1').lower() in ('1','true','yes')
FILTER_DIAGNOSTICS = os.getenv('FILTER_DIAGNOSTICS','0').lower() in ('1','true','yes')  # When enabled, logs exclusion reasons counts
FOREMAN_DIAGNOSTICS = os.getenv('FOREMAN_DIAGNOSTICS','0').lower() in ('1','true','yes')  # When enabled, logs per-WR foreman value distributions & exclusion reasons
FORCE_GENERATION = os.getenv('FORCE_GENERATION','0').lower() in ('1','true','yes')  # When true, ignore hash short‑circuit and always regenerate
REGEN_WEEKS = {w.strip() for w in os.getenv('REGEN_WEEKS','').split(',') if w.strip()}  # Comma list of MMDDYY week ending codes to force regenerate
def _parse_sheet_ids(env_val):
    """Parse comma-separated sheet IDs, skipping non-integer tokens."""
    ids = []
    for s in env_val.split(','):
        s = s.strip()
        if not s:
            continue
        try:
            ids.append(int(s))
        except ValueError:
            logging.warning(f"Ignoring invalid SUBCONTRACTOR_SHEET_IDS token: {s!r}")
    return ids


# Folder-based discovery: Smartsheet folder IDs whose child sheets should be auto-discovered
# Subcontractor folders (child sheets discovered and processed as subcontractor-
# priced sheets; see pipeline/pricing.py for the rate logic). NOTE: production
# keeps the Smartsheet/subcontractor pricing as-is — no reversion to original
# contract rates is performed (revert_subcontractor_price() exists but is only
# exercised by tests, never called in the live pipeline).
SUBCONTRACTOR_FOLDER_IDS = _parse_sheet_ids(os.getenv('SUBCONTRACTOR_FOLDER_IDS', '4232010517505924,2588197684307844'))
# Original contract folders (sheets already at original contract rates)
ORIGINAL_CONTRACT_FOLDER_IDS = _parse_sheet_ids(os.getenv('ORIGINAL_CONTRACT_FOLDER_IDS', '7644752003786628,8815193070299012'))
# VAC Crew detection is now row-level (column-presence-based, no folder/sheet ID config needed).
# Sheets with columns like 'VAC Crew Helping?' and 'Vac Crew Completed Unit?' automatically
# produce vac_crew variant rows during row processing.
# Legacy variables for backward compatibility with tests (no longer used in production)
VAC_CREW_SHEET_IDS = set(_parse_sheet_ids(os.getenv('VAC_CREW_SHEET_IDS', '')))
VAC_CREW_FOLDER_IDS = _parse_sheet_ids(os.getenv('VAC_CREW_FOLDER_IDS', ''))

# --- RATE CONTRACT VERSIONING ---
# Set RATE_CUTOFF_DATE (YYYY-MM-DD) to activate new rate recalculation.
# When set, rows with Snapshot Date >= cutoff get prices recalculated from new rate tables.
# When unset (empty string), all rows keep their SmartSheet Units Total Price (current behavior).
_cutoff_str = os.getenv('RATE_CUTOFF_DATE', '')
try:
    RATE_CUTOFF_DATE = (
        datetime.datetime.strptime(_cutoff_str, '%Y-%m-%d').date()
        if _cutoff_str else None
    )
except ValueError:
    logging.error(f"Invalid RATE_CUTOFF_DATE format: '{_cutoff_str}', expected YYYY-MM-DD. Rate versioning disabled.")
    RATE_CUTOFF_DATE = None

def _sanitize_csv_path(env_var, default):
    """Validate a CSV path from env var, preventing directory traversal and symlink escapes.

    Returns the fully resolved path so that the value passed to open() is
    the same value that was validated (satisfies CodeQL taint analysis).
    """
    raw = (os.getenv(env_var, '') or '').strip() or default
    resolved = os.path.normpath(os.path.realpath(raw))
    cwd = os.path.normpath(os.path.realpath('.'))
    if not resolved.startswith(cwd + os.sep) and resolved != cwd:
        logging.warning(f"⚠️ {env_var} resolves outside working directory: '{raw}'. Using default: '{default}'")
        return os.path.normpath(os.path.realpath(default))
    return resolved

SUBCONTRACTOR_RATE_VARIANTS_ENABLED = os.getenv(
    'SUBCONTRACTOR_RATE_VARIANTS_ENABLED', '1'
).lower() in ('1', 'true', 'yes', 'on')

# Phase 1.1 Bug A (D-02 / SUB-08): pre-acceptance rate-recalc rescue
# for subcontractor sheets. Default-on per the [2026-04-23 00:00]
# Living Ledger rule that any pre-acceptance / data-shape change must
# ship with a rollback flag. Setting '0' reverts Bug A behavior to
# the pre-fix state without affecting Bug B1, B2, or claim-history
# fixes. Pinned in workflow env: block per IN-04.
SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED = os.getenv(
    'SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Phase 1.1 Bug C (D-14 / SUB-11): per-row claim-history attribution
# kill switch. Default-on per the [2026-04-23 00:00] Living Ledger
# rule. Setting '0' reverts Bug C behavior to Phase 1's full-row-set
# helper behavior (the same path as D-12 unconditionally —
# `lookup_attribution` is not invoked and the row's current
# `__helper_foreman` flows through to shadow-variant emission
# unchanged). Pinned in workflow env: block per IN-04.
SUBCONTRACTOR_HELPER_CLAIM_ATTRIBUTION_ENABLED = os.getenv(
    'SUBCONTRACTOR_HELPER_CLAIM_ATTRIBUTION_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Phase 1.1 UAT gap closure (SUB-09 helper dimension): default-ON
# kill switch for the one-time removal of pre-existing legacy
# `_Helper_<name>` (and bare-primary) attachments on TARGET_SHEET_ID
# for subcontractor WRs. These are duplicate-billing leftovers from
# pre-fix merged runs (Task 1 stops NEW ones; this removes OLD ones).
# Set to '0' to skip the destructive cleanup (the duplicates then
# persist until manually removed). Workflow-pinned per [2026-05-15
# 12:00] rule 7.
SUBCONTRACTOR_LEGACY_HELPER_CLEANUP_ENABLED = os.getenv(
    'SUBCONTRACTOR_LEGACY_HELPER_CLEANUP_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Subproject B (2026-05-20): default-ON kill switch for the one-time
# removal of legacy UNPARTITIONED `_ReducedSub` / `_AEPBillable`
# attachments (no `_User_` token, parsed identifier == '') on
# TARGET_SHEET_ID and SUBCONTRACTOR_PPP_SHEET_ID for subcontractor
# WRs. B re-partitions those variants by frozen primary claimer; the
# legacy one-file-per-WR attachments become duplicate-billing
# leftovers (the Phase 1.1 Bug B2 / SUB-09 trap). Set to '0' to skip
# the destructive cleanup (legacy files then persist until manually
# removed). Separate from SUBCONTRACTOR_HELPER_CLAIM_ATTRIBUTION_ENABLED
# (which gates attribution resolution, NOT this cleanup). Workflow-
# pinned per [2026-05-15 12:00] rule 7.
SUBCONTRACTOR_LEGACY_PRIMARY_CLEANUP_ENABLED = os.getenv(
    'SUBCONTRACTOR_LEGACY_PRIMARY_CLEANUP_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Subproject C (2026-05-21): default-ON kill switch that enables
# per-claimer partitioning of ``_VacCrew`` Excel files. When enabled,
# each vac-crew Excel is partitioned by the FROZEN vac-crew claimer
# (``vac_crew`` role from ``billing_audit.attribution_snapshot`` via
# ``resolve_claimer``). When disabled, the legacy one-file-per-WR
# ``_VacCrew`` behavior is preserved exactly. Pinned in workflow
# env: block per [2026-05-15 12:00] rule 7.
VAC_CREW_CLAIM_ATTRIBUTION_ENABLED = os.getenv(
    'VAC_CREW_CLAIM_ATTRIBUTION_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Subproject C (2026-05-21): default-ON kill switch for the one-time
# removal of legacy UNPARTITIONED ``_VacCrew`` attachments (no
# ``_User_`` token, parsed identifier == '') on TARGET_SHEET_ID for
# vac-crew WRs, once those variants are re-partitioned by frozen
# vac-crew claimer. Set to '0' to skip the destructive cleanup (legacy
# files then persist until removed manually). Separate from
# VAC_CREW_CLAIM_ATTRIBUTION_ENABLED (which gates attribution
# resolution, NOT this cleanup). Workflow-pinned per [2026-05-15
# 12:00] rule 7.
VAC_CREW_LEGACY_CLEANUP_ENABLED = os.getenv(
    'VAC_CREW_LEGACY_CLEANUP_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Subproject D (2026-05-25): default-ON kill switch that enables
# per-claimer partitioning of the PRODUCTION primary Excel files. When
# enabled, each non-subcontractor primary Excel is partitioned by the
# FROZEN primary foreman (``primary`` role from
# ``billing_audit.attribution_snapshot`` via ``resolve_claimer``) and
# named ``_User_<claimer>``. When disabled, the legacy one-file-per-WR
# bare primary behavior is preserved exactly. Unlike Subproject B, the
# core primary path NEVER holds on a Supabase outage — it falls back to
# the current foreman and still generates (operator decision: this path
# covers every non-sub WR, so HOLD would suppress all primary billing
# during an outage). Pinned in workflow env: block per [2026-05-15
# 12:00] rule 7.
PRIMARY_CLAIM_ATTRIBUTION_ENABLED = os.getenv(
    'PRIMARY_CLAIM_ATTRIBUTION_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Subproject D (2026-05-25): default-ON kill switch for the one-time
# removal of legacy UNPARTITIONED bare ``primary`` attachments (no
# ``_User_`` token; ``build_group_identity`` parses these to
# ``identifier=None``) on TARGET_SHEET_ID for
# non-subcontractor WRs, once those files are re-partitioned by frozen
# primary claimer. Set to '0' to skip the destructive cleanup (legacy
# duplicates then persist until removed manually). Separate from
# PRIMARY_CLAIM_ATTRIBUTION_ENABLED (which gates attribution
# resolution, NOT this cleanup). Workflow-pinned per [2026-05-15
# 12:00] rule 7.
LEGACY_PRIMARY_PARTITION_CLEANUP_ENABLED = os.getenv(
    'LEGACY_PRIMARY_PARTITION_CLEANUP_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Sub-project E (2026-05-25): durable Supabase change-detection hash store.
# WRITE (default ON): shadow-write the per-group content hash to Supabase
# every run. Harmless even while not authoritative — it populates the
# durable store so a later flip to authoritative finds current hashes and
# skips the one-time regeneration wave.
SUPABASE_HASH_STORE_WRITE_ENABLED = os.getenv(
    'SUPABASE_HASH_STORE_WRITE_ENABLED', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')
# AUTHORITATIVE (default OFF — ship dormant): when ON, (a) the change-
# detection skip gate reads the Supabase group hash (falling back to
# group_state.content_hash, then regenerating on miss/outage — never
# skipping unsafely), (b) generated filenames DROP the _<timestamp>/_<hash>
# tokens (deterministic identity-only names), and (c)
# delete_old_excel_attachments stops relying on the filename-embedded hash.
# Flip to '1' only after the Supabase store is validated in production.
# This is the one-line master revert for all of Sub-project E.
SUPABASE_HASH_STORE_AUTHORITATIVE = os.getenv(
    'SUPABASE_HASH_STORE_AUTHORITATIVE', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Phase 10 (MEM-01/MEM-03): run-memory shadow-write flag family for the new
# ``pipeline_memory`` Supabase schema (sheet_registry / row_state / row_event /
# group_state / run_ledger). Independent of every ``billing_audit`` /
# ``SUPABASE_HASH_STORE_*`` flag above -- a different Supabase schema, a
# different Python client, a different kill switch (10-RESEARCH.md Pitfall 5).
#
# WRITE_ENABLED (default OFF -- ship dormant): the production workflow flips
# this to '1' in a SEPARATE later PR only after a SKIP_UPLOAD real-data dry
# run proves the writer is fail-open and stays inside TIME_BUDGET_MINUTES.
# This is the one-line master revert for the whole run-memory integration:
# with this unset, ``pipeline_memory.client._write_enabled()`` also reads it
# live (defence in depth -- both this constant AND that live re-read must be
# true for a write to happen, so no direct writer call can bypass the flag).
RUN_MEMORY_WRITE_ENABLED = os.getenv(
    'RUN_MEMORY_WRITE_ENABLED', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')
# Phase-local sub-budget (minutes), the same sub-budget pattern the
# retired attachment pre-fetch phase used (Phase 11 Plan 08 / INC-05):
# bounds how long the per-sheet upsert_rows_bulk loop may run so a slow
# Supabase response can never push the ~94-minute production run past
# TIME_BUDGET_MINUTES=165.
RUN_MEMORY_WRITE_MAX_MINUTES = int(
    os.getenv('RUN_MEMORY_WRITE_MAX_MINUTES', '10') or 10
)
# Per-RPC ceiling (seconds) so one stuck upsert_rows_bulk call cannot itself
# consume the whole RUN_MEMORY_WRITE_MAX_MINUTES sub-budget.
RUN_MEMORY_WRITE_RPC_TIMEOUT_SEC = int(
    os.getenv('RUN_MEMORY_WRITE_RPC_TIMEOUT_SEC', '45') or 45
)
# Pre-flight reserve (minutes), the same headroom-reservation pattern the
# retired attachment pre-fetch phase used (Phase 11 Plan 08 / INC-05): the
# memory-write phase is skipped entirely (one WARNING, no partial writes)
# when the remaining session budget would leave less than this much
# headroom for the group/Excel-generation phases that still have to run
# after it.
RUN_MEMORY_WRITE_GENERATION_HEADROOM_MIN = int(
    os.getenv('RUN_MEMORY_WRITE_GENERATION_HEADROOM_MIN', '2') or 2
)

# Phase 11 Plan 02 (INC-01): the frequent run's per-sheet delta-read gate.
# Default OFF -- ship dormant, the direct analog of RUN_MEMORY_WRITE_ENABLED
# (11-CONTEXT.md D-11). Even when this is on, resolve_run_mode()
# (pipeline/orchestrate.py) only resolves to 'incremental' when
# EXECUTION_TYPE == 'production_frequent' -- weekend/weekly-deep/manual
# dispatches stay 'full' regardless of this flag, acting as a standing
# full-mode safety net during the parity burn-in window.
RUN_MEMORY_INCREMENTAL_ENABLED = os.getenv(
    'RUN_MEMORY_INCREMENTAL_ENABLED', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')
# Fixed overlap (minutes), applied ONLY when building the delta-read
# `rows_modified_since` query filter (last_read_at - SAFETY_WINDOW_MINUTES).
# NEVER subtracted at persist time: sheet_registry.last_read_at always
# stores the capture-time instant taken immediately before the read is
# issued (11-CONTEXT.md D-01 supersedes docs/superpowers/specs/
# 2026-08-24-supabase-run-memory-design.md section 4's persist-time
# subtraction, which would compound the overlap every run with no added
# safety). Not self-scaling -- the run cadence is locked by 10-CONTEXT D-07.
SAFETY_WINDOW_MINUTES = int(os.getenv('SAFETY_WINDOW_MINUTES', '15') or 15)

# Phase 13 (AUD-01): audit-memory write flag -- the direct analog of
# RUN_MEMORY_WRITE_ENABLED (D-09). Default OFF -- ship dormant. Gates
# independently of both RUN_MEMORY_* flags above: this flag governs only
# whether an emitted audit_billing_changes.py finding is also persisted to
# the new pipeline_memory.audit_finding / audit_finding_event tables via
# pipeline_memory.upsert_audit_findings; it never affects RUN_MEMORY_WRITE_
# ENABLED's row_state/row_event/group_state/run_ledger writes or vice
# versa. Re-read live in pipeline_memory.client._audit_write_enabled() as
# defence in depth -- both this constant AND that live re-read must be
# true for a write to happen, so no direct writer call can bypass the flag.
AUDIT_MEMORY_ENABLED = os.getenv(
    'AUDIT_MEMORY_ENABLED', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')

# Phase 11 Plan 05 (INC-04, CONTEXT.md D-07/D-08): sub-budget for the
# shadow-incremental parity block (pipeline/parity.py) -- mirrors
# RUN_MEMORY_WRITE_MAX_MINUTES and the sub-budget pattern the retired
# attachment pre-fetch phase used (Phase 11 Plan 08 / INC-05).
# Bounds the D-08 per-sheet delta-probe loop so a slow Supabase/Smartsheet
# response can never push the run past TIME_BUDGET_MINUTES=165. Runs only
# while RUN_MEMORY_WRITE_ENABLED is on and RUN_MEMORY_INCREMENTAL_ENABLED
# is off (D-07) -- the shadow computes and compares, never acts.
RUN_MEMORY_SHADOW_MAX_MINUTES = int(
    os.getenv('RUN_MEMORY_SHADOW_MAX_MINUTES', '10') or 10
)
# Per-call ceiling (seconds) so one stuck delta-probe call cannot itself
# consume the whole RUN_MEMORY_SHADOW_MAX_MINUTES sub-budget -- mirrors
# RUN_MEMORY_WRITE_RPC_TIMEOUT_SEC.
RUN_MEMORY_SHADOW_RPC_TIMEOUT_SEC = int(
    os.getenv('RUN_MEMORY_SHADOW_RPC_TIMEOUT_SEC', '45') or 45
)
# Pre-flight reserve (minutes) -- the shadow parity block is skipped
# entirely (never a partial start) when the remaining session budget
# would leave less than this much headroom for the group/Excel-generation
# phases still to run after it. Mirrors
# RUN_MEMORY_WRITE_GENERATION_HEADROOM_MIN.
RUN_MEMORY_SHADOW_GENERATION_HEADROOM_MIN = int(
    os.getenv('RUN_MEMORY_SHADOW_GENERATION_HEADROOM_MIN', '2') or 2
)

# Phase 2 Plan 05 gap-closure (CR-01): when the bulk lookup_attribution_bulk
# RPC is not yet deployed (PGRST202 -> prefetch status 'rpc_missing'), degrade
# to the already-deployed per-row lookup_attribution path instead of HOLDing
# every B/C/sub-helper row. Default ON so a code-before-RPC deploy ordering
# does NOT suppress billing. A genuine transient outage ('fetch_failure') still
# HOLDs B/C (D-04). The per-row fallback is bounded to the rows actually
# processed this run, so it cannot reintroduce the 137k per-row storm. Set to
# '0' to force the strict bulk-only behavior.
ATTRIBUTION_BULK_PREFETCH_FALLBACK = os.getenv(
    'ATTRIBUTION_BULK_PREFETCH_FALLBACK', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')

# ── Phase 2 Plan 03 (D-06/D-07/D-08): Isolated garbage-attachment remediation ──
# DEFAULT OFF: ``REMEDIATE_CLAIMERS='0'`` so the mode NEVER fires on a scheduled
# cron run. An operator must explicitly set '1' via workflow_dispatch or a local
# shell to activate the sweep. When active, ``main()`` returns immediately after
# the sweep (isolation — no Excel generation occurs in the same session).
REMEDIATE_CLAIMERS = os.getenv(
    'REMEDIATE_CLAIMERS', '0'
).strip().lower() in ('1', 'true', 'yes', 'on')
# DRY_RUN (default ON): first run reports counts without deleting (D-08). Set
# to '0' only after reviewing the dry-run log and confirming the scope is correct.
REMEDIATION_DRY_RUN = os.getenv(
    'REMEDIATION_DRY_RUN', '1'
).strip().lower() in ('1', 'true', 'yes', 'on')
# WINDOW_WEEKS (default 26): sweep only attachments whose week-ending date is
# within the last N weeks. Limits blast radius; set 0 to disable the filter
# (unbounded sweep). Safe-parsed: invalid values fall back to the default with
# an operator WARNING.
_remediation_window_env = os.getenv('REMEDIATION_WINDOW_WEEKS', '26')
try:
    REMEDIATION_WINDOW_WEEKS: int = int(_remediation_window_env)
    if REMEDIATION_WINDOW_WEEKS < 0:
        raise ValueError("negative")
except (ValueError, TypeError):
    logging.warning(
        f"⚠️ REMEDIATION_WINDOW_WEEKS={_remediation_window_env!r} is not a valid "
        f"non-negative integer — falling back to default 26"
    )
    REMEDIATION_WINDOW_WEEKS = 26

# Recent-week scope for the per-row frozen-attribution pre-pass
# (perf hotfix 2026-05-26). The B/C/D claim-attribution pre-passes and
# the subcontractor-helper path each call the ``lookup_attribution``
# Supabase RPC once per completed row. Run unbounded, that resolves
# EVERY completed row across ALL historical weeks (observed: ~137k RPCs
# per run), even though change-detection skips the vast majority of old
# weeks (unchanged + attachment exists) — so the resolved claimer is
# never even used. That eager work scaled with accumulated history and
# blew the workflow time budget.
#
# This gate limits resolution to rows whose ``week_ending`` is within
# the last N weeks of today, making the pre-pass cost track ACTIVE work
# (current + recent edit horizon) instead of total history. Safe by
# construction: an out-of-scope row resolves to use-current at emission,
# but its group is one of two cases — (1) unchanged + attachment exists
# -> skipped, claimer unused (zero impact); or (2) the rare edit to a
# >N-week-old row -> regenerated with the CURRENT foreman (the same
# legacy/no_history fallback the feature already documents). The freeze
# (write) side is UNTOUCHED — every completed row is still frozen during
# generation — so the durable attribution data stays complete.
#
# Phase 2 Plan 02 (D-05): ATTRIBUTION_RESOLUTION_WEEKS removed. The bulk
# prefetch (prefetch_attribution) now covers the exact (wr, week_ending)
# pairs in the current run — no recency scope gate is needed. This fixes
# the production incident (run 26439205107) where the 8-week scope gate
# prevented historical frozen claimers from being resolved, producing
# 372 garbage _User__NO_MATCH / _User_Unknown_Foreman files.

RESET_HASH_HISTORY = os.getenv('RESET_HASH_HISTORY','0').lower() in ('1','true','yes')  # When true, delete ALL existing WR_*.xlsx attachments & local files first; also escalates the run via D-02 trigger 5 (Phase 11 Plan 08, INC-05)
def _normalize_reset_wr(token: str) -> str:
    """Bare WR number for ``RESET_WR_LIST`` membership.

    Every consumer compares against the bare WR token — the attachment
    identity parsed from ``WR_<wr>_WeekEnding_…`` and the group loop's
    sanitized ``wr_num`` — so an operator-typed ``WR_123`` / ``wr123``
    (the runbook's own ``reset_wr_list:WR123;WR456`` example) used to
    match nothing for the purge while still forcing the run-wide reset.
    Strip an optional leading ``WR_`` / ``WR`` (any case) so both spellings
    name the same WR, then canonicalize exactly like the group loop and
    the filename identity do (``str(wr).split('.')[0]`` +
    ``_RE_SANITIZE_HELPER_NAME`` + 50-char cap) so a WR value carrying
    punctuation (``12/34`` -> ``12_34``) still matches both the purge and
    the scoped skip gate (Codex on PR #377).
    """
    t = token.strip()
    if t[:3].upper() == 'WR_':
        t = t[3:]
    elif t[:2].upper() == 'WR' and t[2:3].isdigit():
        t = t[2:]
    t = t.strip().split('.')[0]
    return _RE_SANITIZE_HELPER_NAME.sub('_', t)[:50]


# When provided, only purge these WR numbers (overrides full reset).
RESET_WR_LIST = {
    normalized
    for token in os.getenv('RESET_WR_LIST', '').split(',')
    if (normalized := _normalize_reset_wr(token))
}
# Phase 11 Plan 08 (INC-05, D-12): HASH_HISTORY_PATH and its env-override
# plumbing (_env_hist_path / _default_hist_path) are retired along with the
# local hash-history JSON cache file itself. group_state.content_hash
# (pipeline_memory) is now the sole change-detection skip gate; RESET_HASH_HISTORY
# above still forces full regeneration, now via D-02 trigger 5 against group_state.
HISTORY_SKIP_ENABLED = os.getenv('HISTORY_SKIP_ENABLED','1').lower() in ('1','true','yes')  # Allow skip based on identical stored hash ONLY if attachment still present
ATTACHMENT_REQUIRED_FOR_SKIP = os.getenv('ATTACHMENT_REQUIRED_FOR_SKIP','1').lower() in ('1','true','yes')  # If true, even identical hash regenerates when attachment missing
# Owner decision 2026-08-28: groups whose WR has no target-sheet row are
# not generated. Circuit breaker: if MORE than this share of the run's
# distinct WR values is absent from the target map, the map is probably
# partial or wrong (sheet id / permissions), so the skip is disabled for
# the run and the pipeline falls back to generate-and-warn.
def _parse_unit_ratio(raw: str | None, default: float, name: str) -> float:
    """Parse an env ratio that must be a finite number in ``[0, 1]``;
    anything else (``50`` meant as a percent, ``abc``, ``inf``) falls
    back to *default* with a WARNING instead of disarming a safety
    threshold or crashing configuration import."""
    if raw is None or raw.strip() == '':
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float('nan')
    if not (value == value and 0.0 <= value <= 1.0):
        logging.warning(
            f"⚠️ {name}={raw!r} is not a number in [0, 1]; "
            f"using the default {default}"
        )
        return default
    return value


NO_TARGET_ROW_MAX_MISS_RATIO = _parse_unit_ratio(
    os.getenv('NO_TARGET_ROW_MAX_MISS_RATIO'), 0.5,
    'NO_TARGET_ROW_MAX_MISS_RATIO',
)
KEEP_HISTORICAL_WEEKS = os.getenv('KEEP_HISTORICAL_WEEKS','0').lower() in ('1','true','yes')  # Preserve attachments for weeks not processed this run
if EXTENDED_CHANGE_DETECTION:
    logging.info("🔄 Extended change detection ENABLED (hash includes Foreman, Dept #, Scope, totals, etc.)")
else:
    logging.info("ℹ️ Legacy change detection mode (hash limited to core line item fields)")
if QUIET_LOGGING:
    logging.getLogger().setLevel(logging.WARNING)

# Test/Production modes (controlled by environment variable TEST_MODE)
# PRODUCTION BY DEFAULT: set TEST_MODE=true only for maintenance / dry runs.
TEST_MODE = os.getenv('TEST_MODE', 'false').lower() in ('1','true','yes')
DISABLE_AUDIT_FOR_TESTING = False  # Audit system ENABLED for production monitoring
