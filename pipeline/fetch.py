"""pipeline.fetch — parallel row fetching from Smartsheet source sheets (W3).

Owns the runtime-rebound live-proxy global ``_RATES_FINGERPRINT`` (str),
delegated from the ``generate_weekly_pdfs`` facade via PEP-562 ``__getattr__``
(D-01).  ``get_all_source_rows`` rebinds it (``global _RATES_FINGERPRINT``)
from ``load_rate_versions()`` when a rate cutoff is configured.

GUARD: ``_RATES_FINGERPRINT`` MUST NOT be added to the facade's static
``from pipeline.fetch import ...`` block — a static bind captures the pre-run
value and shadows ``__getattr__``, breaking the change-detection hash (rate
changes would stop triggering regeneration).  ``pipeline.change_detection``
late-imports this module to read the live value (never a module-level import,
to avoid the W2 forward-reference cycle).

PII discipline: aggregate-only logging is preserved byte-for-byte; no per-row
WR / foreman / helper / vac-crew identifiers are emitted at INFO/WARNING.
``PARALLEL_WORKERS`` (<= 8) usage is unchanged (MOD-04).

Symbols relocated from ``generate_weekly_pdfs.py`` (W3):
  get_all_source_rows, _RATES_FINGERPRINT (live-proxy global)
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import sentry_sdk

from pipeline.config import (
    DEBUG_ESSENTIAL_ROWS,
    DEBUG_SAMPLE_ROWS,
    FILTER_DIAGNOSTICS,
    FOREMAN_DIAGNOSTICS,
    HELPER2_ENABLED,
    PARALLEL_WORKERS,
    PER_CELL_DEBUG_ENABLED,
)
from pipeline import foreman_notes as _fn
from pipeline import pricing
from pipeline import reporting_corrections as _rc
from pipeline.types import normalize_helper_value
from pipeline.retry import (
    get_sheet_paged,
    is_cell_limit_error,
    smartsheet_call_with_retry,
)
from pipeline.pricing import (
    OLD_RATES_CSV,
    RATE_RECALC_WEEKLY_FALLBACK,
    _resolve_cu_code,
    _subcontractor_rescue_price,
    load_contract_rates,
    load_rate_versions,
    parse_price,
    recalculate_row_price,
)
from pipeline.utils import (
    _resolve_rate_recalc_cutoff_date,
    _weekly_would_trigger_fallback,
    excel_serial_to_date,
    is_checked,
)
from pipeline.observability import (
    _redact_exception_message,
    rate_loading_scope,
    sentry_add_breadcrumb,
    sentry_capture_sheet_over_cell_limit,
    sentry_capture_with_context,
    sheet_error_scope,
)

logger = logging.getLogger(__name__)

# ── Live-proxy global (D-01) — served to the facade via __getattr__ ──────────
# GUARD: do NOT statically re-export this from the facade (see module docstring).
_RATES_FINGERPRINT: str = ''   # rebound inside get_all_source_rows via `global`

# Fingerprint of the parsed rate tables the most recent
# ``get_all_source_rows()`` call priced rows with ('' = unknown). Taken
# right after ``rate_loading_scope()`` closes. It needs no scope of its
# own: a failure is caught here and logged as a WARNING with the exception
# type only, and Sentry makes events from ERROR logs.
_LAST_RATE_TABLES_FP: str = ''


def _record_rate_tables(*tables: Any) -> None:
    global _LAST_RATE_TABLES_FP
    try:
        payload = json.dumps(
            [*tables, pricing._SUBCONTRACTOR_RATES],
            sort_keys=True, default=str,
        )
        _LAST_RATE_TABLES_FP = hashlib.sha256(
            payload.encode('utf-8')).hexdigest()
    except Exception as exc:  # noqa: BLE001 - never break a fetch
        _LAST_RATE_TABLES_FP = ''
        logging.warning(
            f"⚠️ Rate tables fingerprint unavailable ({type(exc).__name__})"
        )


def get_last_rate_tables_fingerprint() -> str:
    """See ``_LAST_RATE_TABLES_FP``."""
    return _LAST_RATE_TABLES_FP


# Phase 10 (MEM-01): per-sheet Sheet.version watermark, captured inside the
# fetch loop below (the only place a Sheet object is in scope this run).
# THREAD-SAFE: _fetch_and_process_sheet runs under a ThreadPoolExecutor
# (PARALLEL_WORKERS <= 8), so writes to this dict are lock-guarded. This is
# a per-sheet OBSERVATION consumed by pipeline.orchestrate's sheet_registry
# shadow-write hook (Phase 11 INC-01's ifVersionAfter input) -- it must
# NEVER be written onto any row dict, so it cannot influence
# calculate_data_hash() or excel.py's column sampler.
#
# Value type is `int | None`, not a bare `int` (Phase 11 Plan 02 mypy
# Gate 4 fix): `getattr(sheet, 'version', None)` legitimately stores
# `None` when the SDK response carries no usable `.version` attribute --
# `_fetch_and_process_sheet` (an untyped nested closure, so mypy never
# checked its body) already did this; `fetch_sheet_delta` is a properly
# type-annotated top-level function, so mypy correctly caught the same
# real behavior the loose annotation had been hiding.
_LAST_SHEET_VERSIONS: dict[int, int | None] = {}
_LAST_SHEET_VERSIONS_LOCK = threading.Lock()


def get_live_sheet_version(client: Any, sheet_id: Any) -> int | None:
    """The sheet's version on Smartsheet right now, or None if unknown.

    One light call per failed sheet (``pipeline.failed_sheet_hold``); a
    run whose sheets all read cleanly never calls it.
    """
    try:
        result = smartsheet_call_with_retry(
            client.Sheets.get_sheet_version,
            sheet_id,
            label=f"version of failed sheet {sheet_id}",
        )
    except Exception as exc:  # noqa: BLE001 - unknown, never a guess
        logging.warning(
            f"⚠️ Version of failed sheet {sheet_id} could not be read "
            f"({type(exc).__name__})"
        )
        return None
    version = getattr(result, "version", None)
    return version if isinstance(version, int) else None


def get_last_sheet_versions() -> dict[int, int | None]:
    """Return a defensive copy of the per-sheet ``Sheet.version`` watermark
    captured during the most recent ``get_all_source_rows()`` call.

    Empty before the first call this run (the sheet_registry hook's first
    pass, which runs before Phase 2 fetches anything -- see
    ``pipeline/orchestrate.py``'s two-pass registry-write comment).
    """
    with _LAST_SHEET_VERSIONS_LOCK:
        return dict(_LAST_SHEET_VERSIONS)


# Greptile P1 (PR #353): sheet ids whose full read did NOT complete cleanly
# during the most recent ``get_all_source_rows()`` call -- a sheet-access
# failure, a mid-sheet row-processing exception (which leaves a PARTIAL
# ``sheet_rows`` list that is still merged), or a worker failure. The
# weekly deep run's deletion reconciliation reads this so a partial live
# row-id set is never mistaken for a complete read.
_LAST_FULL_READ_FAILED_SHEET_IDS: set = set()
_LAST_FULL_READ_FAILED_LOCK = threading.Lock()


def get_last_full_read_failed_sheet_ids() -> set:
    """Return a defensive copy of the sheet ids whose read failed or was
    only partially processed during the most recent
    ``get_all_source_rows()`` call.

    Empty before the first call this run and reset at the start of every
    call. CALLER CONTRACT: a sheet in this set may still have contributed
    rows to that call's return value (rows processed before the
    exception), so its presence in the merged rows is NOT evidence of a
    complete read.
    """
    with _LAST_FULL_READ_FAILED_LOCK:
        return set(_LAST_FULL_READ_FAILED_SHEET_IDS)


def keep_full_read_failures(sheet_ids: Any) -> None:
    """Add sheets that failed an EARLIER ``get_all_source_rows()`` call.

    An incremental run calls it twice and each call resets the failure
    list. A sheet that failed the first call stays failed, even if the
    second read it: the rows the first call missed never reached run
    memory, so its version is dropped too and the next run reads it all.
    """
    failed = set(sheet_ids)
    with _LAST_FULL_READ_FAILED_LOCK:
        _LAST_FULL_READ_FAILED_SHEET_IDS.update(failed)
    with _LAST_SHEET_VERSIONS_LOCK:
        for sheet_id in failed:
            _LAST_SHEET_VERSIONS.pop(sheet_id, None)


def _is_auth_api_error(exc: Exception) -> bool:
    """Return True when *exc* is a Smartsheet ApiError carrying an HTTP
    401/403 status (revoked/expired API token or removed sheet sharing).

    Prefers the SDK's structured ``exc.error.result.status_code``
    attribute; falls back to matching the serialized error payload
    (``'"statusCode": 403'``) so a plain-Exception wrapper is still
    recognized. Added after the 2026-08-05 incident where every source
    sheet returned 403 and the run died with the unactionable generic
    message "No valid data rows found".
    """
    result = getattr(getattr(exc, 'error', None), 'result', None)
    status = getattr(result, 'status_code', None) if result is not None else None
    if status in (401, 403):
        return True
    msg = str(exc)
    return '"statusCode": 401' in msg or '"statusCode": 403' in msg


# ── Phase 11 Plan 02 (INC-01): per-sheet delta read primitive ────────────
# NOT wired into get_all_source_rows()/PHASE 2 by this plan -- PHASE 2 still
# performs today's full fetch (11-02-PLAN.md <objective>). This is the
# standalone, directly-testable primitive plan 04 restructures PHASE 2
# against once resolve_run_mode() has proven itself in shadow (D-08).

def _is_abbreviated_response(sheet: Any) -> bool:
    """Return True when *sheet* exposes no usable rows.

    Falsy-based (``getattr(..., None)`` truthiness), not an ``is None``
    check: the abbreviated-response shape was proven only against a
    serialized dict in ``scripts/mem04_experiment.py``
    (``"rows" not in raw_response``), never against a live SDK object
    (11-RESEARCH.md Assumption A1). An absent ``rows`` attribute, a
    ``None`` value, and an empty list all mean the same thing at this call
    site -- nothing to process -- so all three are treated identically.
    """
    return not getattr(sheet, 'rows', None)


def compute_rows_modified_since(
    last_read_at: 'datetime.datetime | str',
    safety_window_minutes: int,
) -> str:
    """Return the delta-read ``rows_modified_since`` filter value.

    11-CONTEXT.md D-01: the ``SAFETY_WINDOW_MINUTES`` overlap is applied
    ONLY when building this query filter. ``sheet_registry.last_read_at``
    itself is always persisted as the capture-time instant with NO
    subtraction (``pipeline_memory/writer.py::upsert_sheet_registry`` --
    the design-spec draft's persist-time subtraction is superseded; it
    would compound the overlap every run with no added safety).

    Accepts either an aware ``datetime.datetime`` (the value the caller
    just captured this run) or an ISO-8601 string (the value read back
    from ``sheet_registry.last_read_at`` via
    ``pipeline_memory.reader.get_sheet_watermarks``) -- always returns an
    ISO-8601 string.
    """
    if isinstance(last_read_at, str):
        parsed = datetime.datetime.fromisoformat(
            last_read_at.replace('Z', '+00:00')
        )
    else:
        parsed = last_read_at
    return (
        parsed - datetime.timedelta(minutes=safety_window_minutes)
    ).isoformat()


def fetch_sheet_delta(
    client: Any,
    source: dict,
    last_sheet_version: int | None,
    rows_modified_since: str | None,
) -> dict:
    """One sheet's INC-01 delta read: a cheap ``if_version_after`` probe,
    followed by a ``rows_modified_since`` fetch ONLY when the probe shows
    the sheet changed. NEVER raises -- returns a small, never-raise,
    counts-only dict (the same shape discipline as
    ``pipeline.orchestrate._run_memory_write_phase``'s return value) so a
    caller can branch without exception handling:

    - ``{"escalate": False, "sheet": None, "version": V, "calls": 1}`` --
      unchanged: the probe response was abbreviated and carried a usable
      ``.version``. Zero rows, one API call.
    - ``{"escalate": False, "sheet": <Sheet>, "version": V, "calls": 2}``
      -- changed: the probe was NOT abbreviated (something changed), so a
      second call was issued with ``rows_modified_since``; ``sheet`` is
      that second call's response (the narrower, actually-useful row
      set -- the probe response's rows are discarded).
    - ``{"escalate": True, "reason": "..."}`` -- the probe response was
      abbreviated but carried no ``.version`` (anomalous, cannot confirm
      "unchanged"), or the probe/fetch call raised. NEVER "unchanged" for
      either case (T-11-07 -- a read failure must never be misread as
      "sheet unchanged"; that would silently drop billing rows).
    """
    try:
        column_mapping = source['column_mapping']
        required_column_ids = list(column_mapping.values())
        column_ids_param = ",".join(str(c) for c in required_column_ids)

        with sentry_sdk.start_span(
            op="smartsheet.api",
            name=f"Delta-probe sheet {source['name']}",
        ) as api_span:
            probe = smartsheet_call_with_retry(
                client.Sheets.get_sheet,
                source['id'],
                if_version_after=last_sheet_version,
                column_ids=column_ids_param,
                label=f"delta-probe sheet {source['name']}",
            )
            api_span.set_data("sheet_id", source['id'])
            api_span.set_data("sheet_name", source['name'])

        if _is_abbreviated_response(probe):
            version = getattr(probe, 'version', None)
            if version is None:
                return {
                    "escalate": True,
                    "reason": (
                        "abbreviated response carried no version "
                        "attribute -- cannot confirm sheet is unchanged"
                    ),
                }
            with _LAST_SHEET_VERSIONS_LOCK:
                _LAST_SHEET_VERSIONS[source['id']] = version
            return {
                "escalate": False,
                "sheet": None,
                "version": version,
                "calls": 1,
            }

        # Probe was NOT abbreviated -- the sheet changed. The probe's own
        # rows are discarded; the narrower rows_modified_since fetch is
        # the actually-useful response.
        with sentry_sdk.start_span(
            op="smartsheet.api",
            name=f"Delta-fetch sheet {source['name']}",
        ) as api_span:
            sheet = smartsheet_call_with_retry(
                client.Sheets.get_sheet,
                source['id'],
                rows_modified_since=rows_modified_since,
                column_ids=column_ids_param,
                label=f"delta-fetch sheet {source['name']}",
            )
            api_span.set_data("sheet_id", source['id'])
            api_span.set_data("sheet_name", source['name'])
            api_span.set_data(
                "row_count", len(sheet.rows) if sheet.rows else 0
            )

        version = getattr(sheet, 'version', None)
        with _LAST_SHEET_VERSIONS_LOCK:
            _LAST_SHEET_VERSIONS[source['id']] = version
        return {
            "escalate": False,
            "sheet": sheet,
            "version": version,
            "calls": 2,
        }
    except Exception as exc:
        return {
            "escalate": True,
            "reason": f"delta-read probe raised {type(exc).__name__}: {exc}",
        }


def map_delta_sheet_rows(
    sheet: Any, source: dict, dropped_row_ids: set | None = None,
) -> list[dict[str, Any]]:
    """Map one ``fetch_sheet_delta``-returned ``Sheet``'s raw rows to the
    same ``{mapped_name: value}`` + provenance-key shape
    ``get_all_source_rows`` produces (Phase 11 Plan 04, D-04 Option C) --
    WITHOUT that function's business acceptance gate (``Units
    Completed?`` / non-zero price / CU-no-match / helper-VAC derived
    fields). ``pipeline_memory._run_memory_write_phase`` /
    ``_row_to_payload`` read only RAW mapped columns plus
    ``__source_sheet_id`` / ``__row_id`` / ``__row_modified_at``
    (``pipeline_memory/writer.py::_row_to_payload`` docstring), so none
    of that business logic is needed to feed the shadow write.

    Minimal essential-fields gate ONLY: a row is included when it has
    ANY mapped column AND both ``Work Request #`` and ``Weekly Reference
    Logged Date`` are present -- the SAME two fields
    ``group_source_rows`` itself requires before it will emit a group
    (``pipeline/grouping.py``: "REQUIRE: Work Request # AND ... Weekly
    Reference Logged Date"). This is a STRICT SUPERSET of the full
    acceptance gate (which additionally requires ``Units Completed?``
    and a non-zero price) -- a row PHASE 2b's grouping phase would
    accept is NEVER excluded here, so the affected set this feeds can
    only be too WIDE relative to the real pipeline, never too narrow
    (T-11-18).

    Mirrors the cell-mapping block inside ``get_all_source_rows``'s
    ``_fetch_and_process_sheet`` closure (reverse column map,
    ``__sheet_id`` / ``__source_sheet_id`` / ``__row_id`` /
    ``__row_modified_at`` provenance keys) -- deliberately NOT calling
    into that closure (it is private, and carries the rate-recalc /
    helper / VAC-crew business logic this function intentionally skips).

    NEVER raises: an empty/absent ``sheet.rows`` returns ``[]``.
    """
    if not getattr(sheet, 'rows', None):
        return []

    column_mapping = source.get('column_mapping') or {}
    reverse_column_map = {cid: name for name, cid in column_mapping.items()}

    rows_out: list[dict[str, Any]] = []
    for row in sheet.rows:
        row_data: dict[str, Any] = {}
        for cell in row.cells:
            mapped_name = reverse_column_map.get(cell.column_id)
            if mapped_name:
                raw_val = getattr(cell, 'value', None)
                if raw_val is None:
                    raw_val = getattr(cell, 'display_value', None)
                row_data[mapped_name] = raw_val

        # Codex P1 (PR #353): a MODIFIED row that no longer carries its
        # identity (blank Work Request # / Weekly Reference Logged Date,
        # or every mapped cell cleared) is still a change the delta read
        # surfaced -- its PRIOR (wr, week_ending) group must regenerate.
        # It cannot be upserted (row_state.wr is NOT NULL), so report its
        # row id to the caller, which looks the stored identity up in
        # row_state and widens the affected set with it.
        if (
            not row_data
            or not row_data.get('Work Request #')
            or not row_data.get('Weekly Reference Logged Date')
        ):
            if dropped_row_ids is not None:
                dropped_row_ids.add(row.id)
            continue

        row_data['__sheet_id'] = source['id']
        row_data['__source_sheet_id'] = source['id']
        row_data['__row_id'] = row.id
        _rma = getattr(row, 'modified_at', None)
        if isinstance(_rma, datetime.datetime):
            _rma = _rma.isoformat()
        row_data['__row_modified_at'] = _rma

        rows_out.append(row_data)

    return rows_out


def _detect_helper2_row(
    row_data: dict,
    *,
    sheet_has_helper2_columns: bool,
    units_completed_checked: bool,
) -> bool:
    """Populate Helper #2 row metadata on ``row_data`` and return whether the
    row qualifies as a Helper #2 claim (D-14-04, D-14-05).

    Slot-shifted from the inline Helper #1 detection block above (Foreman
    Helping? -> Foreman Helping? #2, etc.), with one deliberate deviation:
    the raw name is routed through ``normalize_helper_value`` (the
    fabricated-claim guard: blank / ``NA`` / Smartsheet formula-error
    tokens all become non-claims) BEFORE the truthiness check, instead of
    Helper #1's bare ``str(...).strip()``. Helper #1's own inherited "NA"
    quirk is intentionally left unmodified (out of scope this phase).

    Gated on ``HELPER2_ENABLED`` and the per-sheet capability boolean so
    the whole path is inert when the flag is off or the sheet lacks the
    three key Helper #2 columns (D-14-12 / D-14-04) -- extracted as a
    standalone function (rather than inlined like Helper #1's block) so it
    is directly unit-testable without a full Smartsheet fetch mock.
    """
    if not (HELPER2_ENABLED and sheet_has_helper2_columns):
        row_data['__is_helper2_row'] = False
        return False

    foreman_helping2_val = row_data.get('Foreman Helping? #2')
    helper2_name = normalize_helper_value(foreman_helping2_val)
    helping_foreman2_completed = row_data.get('Helping Foreman #2 Completed Unit?')
    helping_foreman2_completed_checked = is_checked(helping_foreman2_completed)

    is_helper2_row = bool(
        helper2_name
        and helping_foreman2_completed_checked
        and units_completed_checked
    )

    if is_helper2_row:
        row_data['__is_helper2_row'] = True
        row_data['__helper2_foreman'] = helper2_name
        row_data['__helper2_dept'] = normalize_helper_value(
            row_data.get('Helper #2 Dept #')
        )
        row_data['__helper2_job'] = normalize_helper_value(
            row_data.get('Helper #2 Job #')
        )
    else:
        row_data['__is_helper2_row'] = False

    return is_helper2_row


def get_all_source_rows(client, source_sheets):
    """Fetch rows from all source sheets with filtering.
    
    Implements direct column-based foreman assignment with helper row detection.
    
    Args:
        client: Smartsheet client instance
        source_sheets: List of source sheet configurations
    
    Foreman assignment logic:
    - Primary: Use "Foreman Assigned?" column if present
    - Fallback: Use "Foreman" column text
    - Final fallback: "Unknown Foreman"
    
    Helper row detection:
    - Identifies rows where "Foreman Helping?" has a value AND
      both "Helping Foreman Completed Unit?" and "Units Completed?" are checked
    - Helper rows are tagged with __is_helper_row=True and helper metadata
    - No matching, no cache lookup, completely unchanged behavior
    - Triggers when: no cache, no cache entry, no matches found

    Improvements:
      • Per‑cell debug logging limited by DEBUG_SAMPLE_ROWS (env tunable)
      • Essential field summary limited by DEBUG_ESSENTIAL_ROWS
      • Single concise summary for unmapped columns with a small sample of values
      • Greatly reduces 'Unknown' spam while preserving early transparency
    """
    # Phase 09 W3 (D-01): bind the runtime-mutable rate/recalc inputs and the
    # discovery live-proxy globals from the facade so test-time rebinds on
    # generate_weekly_pdfs.NAME are honoured and the post-discovery
    # SUBCONTRACTOR_SHEET_IDS / _FOLDER_DISCOVERED_ORIG_IDS bindings are seen.
    # _RATES_FINGERPRINT stays this module's own global (rebound below).
    import generate_weekly_pdfs as _gwp  # noqa: PLC0415
    RATE_CUTOFF_DATE = _gwp.RATE_CUTOFF_DATE
    RATE_RECALC_SKIP_ORIGINAL_CONTRACT = _gwp.RATE_RECALC_SKIP_ORIGINAL_CONTRACT
    SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED = (
        _gwp.SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED
    )
    SUBCONTRACTOR_SHEET_IDS = _gwp.SUBCONTRACTOR_SHEET_IDS
    _FOLDER_DISCOVERED_ORIG_IDS = _gwp._FOLDER_DISCOVERED_ORIG_IDS
    merged_rows = []
    # Sheet IDs that failed with a 401/403 ApiError. list.append is
    # atomic under the GIL, so the worker threads below can share this
    # accumulator without extra locking.
    auth_error_sheet_ids = []
    # Greptile P1 (PR #353): every sheet whose read did not complete
    # cleanly (auth or not, whole-sheet or mid-sheet). Same GIL-atomic
    # list.append sharing as auth_error_sheet_ids above.
    failed_sheet_ids = []
    # Greptile P1 (PR #463): over-cell-limit sheets whose PAGED read
    # failed. Unlike an ordinary failed sheet these abort the whole
    # call after the pool drains (see the raise below).
    over_limit_failed_sheet_ids = []
    with _LAST_FULL_READ_FAILED_LOCK:
        _LAST_FULL_READ_FAILED_SHEET_IDS.clear()
    global_row_counter = 0
    # Load new rate versions if rate cutoff is configured
    global _RATES_FINGERPRINT
    _rate_cu_to_group = {}
    _rate_new_primary = {}
    _rate_new_arrowhead = {}
    with rate_loading_scope():
        original_rates = load_contract_rates(OLD_RATES_CSV)
        if RATE_CUTOFF_DATE:
            (
                _rate_cu_to_group, _rate_new_primary,
                _rate_new_arrowhead, _RATES_FINGERPRINT,
            ) = load_rate_versions()
    _record_rate_tables(
        original_rates, _rate_cu_to_group, _rate_new_primary)
    exclusion_counts = {
        'missing_work_request': 0,
        'missing_weekly_reference_logged_date': 0,
        'units_not_completed': 0,
        'price_missing_or_zero': 0,
        'cu_no_match': 0,
        'accepted': 0
    }
    # Detailed per‑WR diagnostics
    foreman_raw_counts = collections.defaultdict(lambda: collections.Counter())  # wr -> Counter(foreman values as-seen)
    wr_exclusion_reasons = collections.defaultdict(lambda: collections.Counter())  # wr -> Counter(reason)

    # Reporting corrections: load the (cached) correction file ONCE, on
    # this thread, before the fetch workers start (empty when off; an
    # unexpected error means feature off, never a failed fetch).
    try:
        _corr_sheet_ids = _rc.correction_sheet_ids()
    except Exception:  # noqa: BLE001
        logging.error("🚫 Reporting corrections unavailable; feature off")
        _corr_sheet_ids = set()

    def _fetch_and_process_sheet(source, final_attempt=True):
        """Fetch and process a single source sheet.

        Returns (rows, sheet_exclusion_counts, sheet_foreman_counts,
        sheet_wr_exclusion_reasons, row_count).

        ``final_attempt=False`` is the first pass: a failure is recorded
        for the second try but only logged as a WARNING (no Sentry event).
        """
        sheet_rows = []
        sheet_exclusion_counts = {
            'missing_work_request': 0,
            'missing_weekly_reference_logged_date': 0,
            'units_not_completed': 0,
            'price_missing_or_zero': 0,
            'cu_no_match': 0,
            'accepted': 0
        }
        sheet_foreman_counts = collections.defaultdict(lambda: collections.Counter())
        sheet_wr_exclusion_reasons = collections.defaultdict(lambda: collections.Counter())
        sheet_row_counter = 0
        # Phase 14 Plan 07 (D-14-02): tracks whether ANY row this run
        # qualified as a Helper #2 completion on a Helper #2-capable
        # sheet -- distinguishes "capability present but nothing
        # qualified" from "capability absent" in the post-loop summary
        # below (two of D-14-02's four distinguishable conditions).
        sheet_helper2_qualified_seen = False
        # Track post-cutoff rate recalc outcomes for operator visibility
        # ('skipped' covers rows where Snapshot Date>=cutoff but the new
        # rates table has no matching group/CU, so the SmartSheet price
        # is retained — the known VAC-crew pricing-lag signal).
        # 'fallback_applied' counts rows routed through the
        # Weekly-Ref-Date fallback (blank Snapshot Date with
        # Weekly Reference Logged Date>=cutoff); it is path-tracking and
        # is independent of recalc outcome, so it is NOT mutually
        # exclusive with 'recalculated' / 'skipped'.
        sheet_rate_recalc_counts = {
            'recalculated': 0,
            'skipped': 0,
            'fallback_applied': 0,
        }
        sheet_rate_recalc_skipped_cus = collections.Counter()
        try:
            logging.info(f"⚡ Processing: {source['name']} (ID: {source['id']})")
            is_subcontractor_sheet = source['id'] in SUBCONTRACTOR_SHEET_IDS
            # Smartsheet-native pricing guard: sheets discovered via
            # ORIGINAL_CONTRACT_FOLDER_IDS already produce their
            # Units Total Price from Smartsheet's internal formula for
            # post-cutoff rows with Units Completed? = true. The
            # Python-side recalc must NOT overwrite that value.
            # See RATE_RECALC_SKIP_ORIGINAL_CONTRACT env var declaration
            # for the full rationale and the kill-switch.
            is_original_contract_sheet = source['id'] in _FOLDER_DISCOVERED_ORIG_IDS
            _skip_recalc_original_contract = (
                RATE_CUTOFF_DATE is not None
                and RATE_RECALC_SKIP_ORIGINAL_CONTRACT
                and is_original_contract_sheet
                and not is_subcontractor_sheet
            )
            if _skip_recalc_original_contract:
                logging.info(
                    f"🛡️ Skipping Python rate recalc for {source['name']} "
                    f"(ID: {source['id']}) — sheet is in ORIGINAL_CONTRACT_FOLDER_IDS "
                    f"and Smartsheet-native pricing is authoritative for post-cutoff rows"
                )

            try:
                # Fetch sheet once (no column history); include columns to support unmapped summary
                # PERFORMANCE FIX: Use column_ids parameter to only fetch mapped columns
                column_mapping = source['column_mapping']
                required_column_ids = list(column_mapping.values())
                # Join into a comma-separated string so the Smartsheet API
                # receives a single ?columnIds=1,2,3 parameter.  Passing a
                # Python list causes requests to emit repeated params
                # (?columnIds=1&columnIds=2) which the API silently ignores,
                # returning all columns and triggering error 4000 on large sheets.
                column_ids_param = ",".join(str(c) for c in required_column_ids)
                with sentry_sdk.start_span(op="smartsheet.api", name=f"Fetch sheet {source['name']}") as api_span:
                    # Retry transient API errors (4000 on large sheets, server
                    # timeouts, network drops) before the existing per-sheet
                    # handler drops the sheet. Bounded total backoff respects
                    # PARALLEL_WORKERS / TIME_BUDGET (see pipeline.retry).
                    try:
                        sheet = smartsheet_call_with_retry(
                            client.Sheets.get_sheet,
                            source['id'],
                            column_ids=column_ids_param,
                            label=f"fetch sheet {source['name']}",
                        )
                    except Exception as _limit_exc:
                        # 2026-12 outage: a sheet over Smartsheet's
                        # cell limit refuses every unpaged read (API
                        # 5732) but serves the same rows page by page.
                        # get_sheet_paged fails closed if the pages
                        # disagree, so a failed read is never a short
                        # one, and a failed paged read aborts the run
                        # (over_limit_failed_sheet_ids, raised below).
                        if not is_cell_limit_error(_limit_exc):
                            raise
                        logging.warning(
                            f"🧱 {source['name']} (ID: {source['id']}) is "
                            "over Smartsheet's cell limit; reading it in "
                            "pages. Archive rows or delete unused columns "
                            "on the sheet."
                        )
                        try:
                            sheet = get_sheet_paged(
                                client,
                                source['id'],
                                column_ids=column_ids_param,
                                label=f"fetch sheet {source['name']}",
                            )
                        except Exception:
                            over_limit_failed_sheet_ids.append(
                                source['id'])
                            raise
                        try:
                            sentry_capture_sheet_over_cell_limit(
                                source['id'], "fetch")
                            api_span.set_data(
                                "paged_over_cell_limit", True)
                        except Exception as _telemetry_exc:
                            # Copilot review (PR #463): the paged read
                            # succeeded; a telemetry error must not
                            # drop the sheet through the handler below.
                            logging.warning(
                                "⚠️ Over-cell-limit telemetry failed for "
                                f"sheet ID {source['id']} "
                                f"({type(_telemetry_exc).__name__}); "
                                "its rows are kept."
                            )
                    try:
                        api_span.set_data("sheet_id", source['id'])
                        api_span.set_data("sheet_name", source['name'])
                        api_span.set_data("row_count", len(sheet.rows) if sheet.rows else 0)
                        api_span.set_data("column_count", len(required_column_ids))
                    except Exception as _span_exc:
                        # Copilot review (PR #463): the sheet is
                        # already read; a span annotation error must
                        # not drop it through the handler below.
                        logging.warning(
                            "⚠️ Fetch span annotation failed for "
                            f"sheet ID {source['id']} "
                            f"({type(_span_exc).__name__}); "
                            "its rows are kept."
                        )

                # Phase 10 (MEM-01): capture this sheet's own Sheet.version
                # watermark -- getattr-defensive, None on absence. See the
                # module-level _LAST_SHEET_VERSIONS docstring: this is a
                # per-sheet OBSERVATION only and is NEVER written onto any
                # row dict, so it cannot influence calculate_data_hash() or
                # excel.py's column sampler.
                with _LAST_SHEET_VERSIONS_LOCK:
                    _LAST_SHEET_VERSIONS[source['id']] = getattr(
                        sheet, 'version', None
                    )

                logging.info(f"📋 Available mapped columns in {source['name']}: {list(column_mapping.keys())}")
                
                # PERFORMANCE: Pre-build reverse mapping for O(1) cell lookups (column_id -> field_name)
                reverse_column_map = {cid: name for name, cid in column_mapping.items()}
                
                # Debug: Check if Weekly Reference Logged Date is mapped
                if 'Weekly Reference Logged Date' in column_mapping:
                    logging.info(f"✅ Weekly Reference Logged Date column found with ID: {column_mapping['Weekly Reference Logged Date']}")
                else:
                    logging.warning(f"❌ Weekly Reference Logged Date column NOT found in mapping")
                    logging.info(f"   Available mappings: {column_mapping}")
                
                # HELPER DETECTION LOGGING: Check if helper columns are present
                helper_columns = ['Foreman Helping?', 'Helping Foreman Completed Unit?', 'Helper Dept #', 'Helper Job #']
                found_helper_cols = [col for col in helper_columns if col in column_mapping]
                if found_helper_cols:
                    logging.info(f"🔧 Helper columns found in {source['name']}: {found_helper_cols}")
                    if len(found_helper_cols) == 4:
                        logging.info(f"✅ All 4 helper columns present - helper detection will be active for this sheet")
                    else:
                        missing = [col for col in helper_columns if col not in column_mapping]
                        logging.warning(f"⚠️ Missing helper columns in {source['name']}: {missing}")
                else:
                    logging.info(f"ℹ️ No helper columns found in {source['name']} - helper detection disabled for this sheet")

                # VAC CREW DETECTION: Check if VAC Crew columns are present (row-level detection)
                vac_crew_columns = ['VAC Crew Helping?', 'Vac Crew Completed Unit?', 'VAC Crew Dept #', 'Vac Crew Job #']
                found_vac_crew_cols = [col for col in vac_crew_columns if col in column_mapping]
                # Sheet has VAC Crew capability if at least the two key columns are mapped
                sheet_has_vac_crew_columns = 'VAC Crew Helping?' in column_mapping and 'Vac Crew Completed Unit?' in column_mapping

                # HELPER #2 DETECTION (Phase 14, D-14-04): hard capability
                # gate mirroring sheet_has_vac_crew_columns above rather
                # than Helper #1's log-only 4-column check. 'Foreman
                # Helper #2 Active?' / 'Foreman Helper #2 Email' are
                # optional metadata and never gate.
                sheet_has_helper2_columns = (
                    'Foreman Helping? #2' in column_mapping
                    and 'Helping Foreman #2 Completed Unit?' in column_mapping
                    and 'Helper #2 Dept #' in column_mapping
                )
                if sheet_has_helper2_columns:
                    logging.info(f"🔧 Helper #2 columns present in {source['name']} - Helper #2 detection active for this sheet")
                else:
                    logging.info(f"ℹ️ helper2_capability_unavailable: Helper #2 columns not present in {source['name']} - Helper #2 detection disabled for this sheet")
                # Codex P1 guardrail: the Weekly-Ref-Date recalc
                # fallback is ONLY meaningful on sheets that actually
                # map a Snapshot Date column. When a (legacy) sheet
                # has ``Weekly Reference Logged Date`` but no
                # ``Snapshot Date`` mapping, ``row_data.get('Snapshot
                # Date')`` is None for every row and the fallback
                # would silently re-price the whole sheet by weekly
                # date — changing the cutoff basis rather than
                # rescuing current-week automation-lag rows. Gate the
                # fallback on the column's presence so legacy sheets
                # preserve exactly the pre-fix behaviour (no recalc
                # when Snapshot Date is absent).
                sheet_has_snapshot_date_column = 'Snapshot Date' in column_mapping
                if found_vac_crew_cols:
                    logging.info(f"🚐 VAC Crew columns found in {source['name']}: {found_vac_crew_cols}")
                    if sheet_has_vac_crew_columns:
                        logging.info(f"✅ VAC Crew detection active for this sheet (key columns present)")
                    else:
                        missing = [col for col in vac_crew_columns if col not in column_mapping]
                        logging.warning(f"⚠️ Missing VAC Crew columns in {source['name']}: {missing}")
                else:
                    logging.debug(f"ℹ️ No VAC Crew columns in {source['name']} - VAC Crew detection disabled for this sheet")

                # Note: Unmapped column logging skipped - we now only fetch mapped columns for performance
                # This reduces API payload size by ~64% and prevents Error 4000 for large sheets

                # Reporting corrections: recovery is only possible on a
                # sheet the active correction file lists (False when off).
                _corr_active = source['id'] in _corr_sheet_ids

                # Process all rows
                for row in sheet.rows:
                    row_data = {}

                    # Per‑cell debug logging only for the earliest rows overall
                    # PERFORMANCE: Use early continue to avoid logging overhead in production
                    _should_debug_cells = PER_CELL_DEBUG_ENABLED and sheet_row_counter < DEBUG_SAMPLE_ROWS
                    if _should_debug_cells:
                        logging.info(f"🔍 DEBUG: Processing row with {len(row.cells)} cells (sheet row #{sheet_row_counter+1})")
                        for cell in row.cells:
                            mapped_name = reverse_column_map.get(cell.column_id)
                            # Phase 15 (PR #436): free-text notes never
                            # reach the per-cell debug log.
                            if mapped_name == _fn.NOTES_KEY:
                                continue
                            if mapped_name:
                                val = cell.display_value if cell.display_value is not None else cell.value
                                if val is not None:
                                    logging.info(f"   Cell {cell.column_id}: '{mapped_name}' = '{val}'")

                    # Build mapped row data using pre-built reverse mapping for O(1) lookup
                    for cell in row.cells:
                        mapped_name = reverse_column_map.get(cell.column_id)
                        if mapped_name:
                            raw_val = getattr(cell, 'value', None)
                            if raw_val is None:
                                raw_val = getattr(cell, 'display_value', None)
                            row_data[mapped_name] = raw_val

                    # Attach provenance metadata for audit (used to fetch selective cell history later)
                    if row_data:
                        row_data['__sheet_id'] = source['id']
                        # Phase 01 Plan 03 / Plan 09 (WR-06): also expose
                        # the sheet id under the canonical
                        # ``__source_sheet_id`` name. Phase 1's
                        # subcontractor variant gate in
                        # ``group_source_rows`` AND the missing-CU
                        # attribution loop in ``main()`` both read
                        # ``__source_sheet_id`` per WR-06. The legacy
                        # ``__sheet_id`` write is retained above for
                        # back-compat with any future reader that
                        # might still touch it — drop in a follow-up
                        # cleanup once a full pass confirms no other
                        # reader exists.
                        row_data['__source_sheet_id'] = source['id']
                        row_data['__row_id'] = row.id
                        # Phase 10 (MEM-02): raw Smartsheet row-modified
                        # timestamp -- the only place it's reachable, used
                        # by MEM-04's passive script. getattr()-defensive;
                        # ISO-serialise a datetime. Leading "__" -> skipped
                        # by excel.py's column sampler and invisible to
                        # calculate_data_hash() (named-field .get() only).
                        _rma = getattr(row, 'modified_at', None)
                        if isinstance(_rma, datetime.datetime):
                            _rma = _rma.isoformat()
                        row_data['__row_modified_at'] = _rma

                    # Essential field summary for earliest rows (gated to reduce I/O)
                    _should_log_essentials = sheet_row_counter < DEBUG_ESSENTIAL_ROWS
                    if _should_log_essentials:
                        essential_fields = [
                            'Weekly Reference Logged Date', 'Snapshot Date', 'Units Completed?',
                            'Units Total Price', 'Work Request #'
                        ]
                        debug_essentials = {f: row_data.get(f) for f in essential_fields}
                        logging.info(f"   ESSENTIAL FIELDS: {debug_essentials}")

                    # Process row if it has any mapped data
                    if row_data:
                        work_request = row_data.get('Work Request #')
                        weekly_date = row_data.get('Weekly Reference Logged Date')
                        price_raw = row_data.get('Units Total Price')
                        price_val = parse_price(price_raw)

                        # --- SUBCONTRACTOR PRICING ---
                        # Subcontractor (Arrowhead) sheets always keep their SmartSheet
                        # pricing as-is. Rate recalculation only applies to primary
                        # (non-subcontractor) sheets. Subcontractor new rates will be
                        # enabled separately when a subcontractor cutoff date is provided.
                        # --- END SUBCONTRACTOR PRICING ---

                        # Pre-acceptance rate recalculation: for cutoff-eligible rows,
                        # recalculate price BEFORE the has_price check so rows with
                        # zero/blank SmartSheet prices can still be accepted if the
                        # new rate produces a valid non-zero amount.
                        # NOTE: Subcontractor (Arrowhead) sheets are EXCLUDED from
                        # recalculation until a separate subcontractor cutoff date is
                        # provided. They keep SmartSheet pricing as-is for now.
                        _rate_recalc_ran_for_row = False
                        _recalc_outcome = None
                        _recalc_via_fallback = False
                        # ``_skip_recalc_original_contract`` is sheet-level
                        # (computed once above, logged once per sheet) —
                        # adding it to this row-level gate avoids per-row
                        # log spam while still short-circuiting every row
                        # on an original-contract folder sheet. Subcontractor
                        # exclusion stays primary; the original-contract
                        # skip only kicks in when Smartsheet-native pricing
                        # is authoritative for the whole sheet.
                        if (
                            RATE_CUTOFF_DATE
                            and _rate_new_primary
                            and not is_subcontractor_sheet
                            and not _skip_recalc_original_contract
                        ):
                            # Primary gate is Snapshot Date; the helper
                            # transparently falls back to Weekly
                            # Reference Logged Date when Snapshot Date
                            # is blank AND RATE_RECALC_WEEKLY_FALLBACK
                            # is enabled. This rescues current-week
                            # rows (VAC crew / helper) that would
                            # otherwise silently drop at the has_price
                            # gate with zero price.
                            effective_cutoff_date, _recalc_via_fallback = (
                                _resolve_rate_recalc_cutoff_date(
                                    row_data,
                                    RATE_CUTOFF_DATE,
                                    # See ``sheet_has_snapshot_date_column``
                                    # — disable the fallback on sheets
                                    # that never map Snapshot Date so
                                    # we don't re-price whole legacy
                                    # sheets by weekly date.
                                    weekly_fallback_enabled=(
                                        RATE_RECALC_WEEKLY_FALLBACK
                                        and sheet_has_snapshot_date_column
                                    ),
                                )
                            )

                            if effective_cutoff_date is not None:
                                old_price = price_val
                                _recalc_status = {}
                                price_val = recalculate_row_price(
                                    row_data,
                                    _rate_cu_to_group,
                                    _rate_new_primary,
                                    out_status=_recalc_status,
                                )
                                _rate_recalc_ran_for_row = True
                                _recalc_outcome = _recalc_status.get('outcome')
                                if _recalc_via_fallback:
                                    sheet_rate_recalc_counts['fallback_applied'] += 1
                                if _recalc_outcome == 'recalculated':
                                    sheet_rate_recalc_counts['recalculated'] += 1
                                    if price_val != old_price:
                                        _via = ' via Weekly-Ref-Date fallback' if _recalc_via_fallback else ''
                                        logging.debug(
                                            f"Rate recalc{_via}: CU={row_data.get('CU')}, "
                                            f"old=${old_price:.2f} -> new=${price_val:.2f}, "
                                            f"effective_cutoff_date={effective_cutoff_date}"
                                        )
                                elif _recalc_outcome == 'missing_rate':
                                    # Only count as "skipped" in the
                                    # per-sheet summary when recalc
                                    # explicitly reported that neither
                                    # the mapped group nor the CU code
                                    # is in the new rates table — that
                                    # is the actionable signal for
                                    # updating NEW_RATES_CSV. Outcomes
                                    # like 'invalid_quantity' /
                                    # 'zero_rate' are data-entry or
                                    # contract gaps and are intentionally
                                    # excluded so the summary WARNING
                                    # and top-CU list stay accurate.
                                    sheet_rate_recalc_counts['skipped'] += 1
                                    # Always attribute the skip to a
                                    # CU bucket so the per-sheet
                                    # "N skipped / Top CUs: ..." summary
                                    # totals stay aligned. Blank CU rows
                                    # are attributed to '<blank>' so
                                    # operators can see that category
                                    # and investigate the missing CU
                                    # code separately.
                                    cu_val = _resolve_cu_code(row_data) or '<blank>'
                                    sheet_rate_recalc_skipped_cus[cu_val] += 1

                        # Phase 1.1 Bug A (D-01..D-03 / SUB-08):
                        # pre-acceptance rate-recalc rescue for
                        # subcontractor sheets. Mirrors the
                        # [2026-04-23 00:00] VAC-crew Weekly-Ref-Date
                        # fallback pattern (additive branch alongside
                        # the existing primary-rate gate above, NOT a
                        # modification of it). Subcontractor operators
                        # populate helper-foreman events BEFORE pricing
                        # is finalized; SmartSheet ``Units Total Price``
                        # is commonly blank/zero on those rows. Without
                        # this rescue, the row drops at the has_price
                        # gate below and helper-detection never fires.
                        # Mutates row_data['Units Total Price'] in
                        # addition to price_val so the has_price gate's
                        # ``price_raw not in (None, "", "$0", ...)``
                        # clause also passes — same in-place pattern
                        # as ``recalculate_row_price`` at L1751.
                        if (
                            is_subcontractor_sheet
                            and SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED
                            and price_val <= 0
                        ):
                            _rescued = _subcontractor_rescue_price(row_data)
                            if _rescued > 0:
                                price_val = _rescued
                                row_data['Units Total Price'] = _rescued
                                # Telemetry hook for downstream Sentry
                                # breadcrumbs + the e2e regression
                                # test in Plan 01.1-05.
                                row_data['__subcontractor_rescued'] = True
                                if FILTER_DIAGNOSTICS and sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                                    # PII marker "Subcontractor pre-
                                    # acceptance rescue" added to
                                    # _PII_LOG_MARKERS in Task 1. Log
                                    # body embeds WR + CU. ``wr_key_for_diag``
                                    # is not yet initialized in this
                                    # scope (it lands at L3723 below),
                                    # so derive it here from the row's
                                    # raw Work Request # via the same
                                    # ``str(work_request).split('.')[0]``
                                    # pattern.
                                    _wr_diag = (
                                        str(work_request).split('.')[0]
                                        if work_request else '<unknown>'
                                    )
                                    logging.info(
                                        f"💲 Subcontractor pre-acceptance rescue: "
                                        f"WR={_wr_diag}, "
                                        f"CU={row_data.get('CU')}, "
                                        f"rescued=${_rescued:.2f}"
                                    )

                        # Reporting corrections (opt-in, owner-approved):
                        # an explicitly listed row whose two date cells
                        # are blank is admitted with reporting-only
                        # __corr_* fields. Raw cells, __mem_* images and
                        # the rate-recalc inputs above are untouched;
                        # every other blank-date row keeps today's gate.
                        if not weekly_date and _corr_active:
                            try:
                                _corr_rec = _rc.recovery_for_row(
                                    row_data, source['id'], row.id,
                                )
                            except Exception:  # noqa: BLE001
                                _corr_rec = None  # never recover on a bug
                            if _corr_rec:
                                row_data.update(_corr_rec)
                                weekly_date = _corr_rec['__corr_week_ending']
                                logging.warning(
                                    "✏️ Reporting correction recovery: "
                                    f"row {row.id} for WR "
                                    f"{str(work_request).split('.')[0]} "
                                    "admitted with blank source dates"
                                )

                        price_raw = row_data.get('Units Total Price')
                        has_price = (price_raw not in (None, "", "$0", "$0.00", "0", "0.0")) and price_val > 0
                        units_completed = row_data.get('Units Completed?')
                        units_completed_checked = is_checked(units_completed)

                        if sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                            logging.info(f"🔍 Row data sample: WR={work_request}, Price={price_val}, Date={weekly_date}, Units Completed={units_completed} ({units_completed_checked})")

                        # Record raw foreman regardless of acceptance (if WR exists)
                        wr_key_for_diag = None
                        if work_request:
                            wr_key_for_diag = str(work_request).split('.')[0]
                            fr_val = (row_data.get('Foreman') or '').strip() or '<<blank>>'
                            sheet_foreman_counts[wr_key_for_diag][fr_val] += 1

                        # Acceptance logic (STRICT: Units Completed? must be checked/true)
                        if work_request and weekly_date and units_completed_checked and has_price:
                            # CU no-match exclusion: drop backend placeholder rows like "#NO MATCH..."
                            cu_raw = (row_data.get('CU') or row_data.get('Billable Unit Code') or '')
                            cu_text = str(cu_raw).strip().upper()
                            # Exclude any backend placeholder variants like '#NO MATCH' or 'NO MATCH'
                            if 'NO MATCH' in cu_text:
                                sheet_exclusion_counts['cu_no_match'] += 1
                                if wr_key_for_diag:
                                    sheet_wr_exclusion_reasons[wr_key_for_diag]['cu_no_match'] += 1
                                if FILTER_DIAGNOSTICS and sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                                    logging.info(f"🚫 Excluding row for WR {wr_key_for_diag} due to CU 'NO MATCH' placeholder: raw='{cu_raw}'")
                                # Skip appending this row
                                sheet_row_counter += 1
                                continue
                            # Helper row detection (before foreman assignment)
                            # Helper criteria: Foreman Helping? non-blank AND both checkboxes checked
                            # Handle None values safely with defensive str() conversion to prevent float/strip errors
                            foreman_helping_val = row_data.get('Foreman Helping?')
                            helper_name = str(foreman_helping_val).strip() if foreman_helping_val else ''
                            helping_foreman_completed = row_data.get('Helping Foreman Completed Unit?')
                            helping_foreman_completed_checked = is_checked(helping_foreman_completed)
                            
                            is_helper_row = bool(helper_name and helping_foreman_completed_checked and units_completed_checked)
                            
                            # HELPER DETECTION LOGGING: Log criteria evaluation for sample rows (gated behind FILTER_DIAGNOSTICS)
                            if FILTER_DIAGNOSTICS and sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                                logging.info(f"🔧 Helper detection criteria for row {sheet_row_counter+1}:")
                                logging.info(f"   Foreman Helping?: '{foreman_helping_val}' -> helper_name='{helper_name}'")
                                logging.info(f"   Helping Foreman Completed Unit?: {helping_foreman_completed} -> checked={helping_foreman_completed_checked}")
                                logging.info(f"   Units Completed?: {units_completed} -> checked={units_completed_checked}")
                                logging.info(f"   is_helper_row: {is_helper_row}")
                            
                            if is_helper_row:
                                # Populate helper metadata (with safe None handling and defensive str() conversion)
                                row_data['__is_helper_row'] = True
                                row_data['__helper_foreman'] = helper_name
                                helper_dept_val = row_data.get('Helper Dept #')
                                helper_job_val = row_data.get('Helper Job #')
                                row_data['__helper_dept'] = str(helper_dept_val).strip() if helper_dept_val else ''
                                row_data['__helper_job'] = str(helper_job_val).strip() if helper_job_val else ''
                                
                                # HELPER DETECTION LOGGING: Log first 10 helper rows per sheet for transparency (gated behind FILTER_DIAGNOSTICS)
                                if FILTER_DIAGNOSTICS and sheet_row_counter < 10:
                                    logging.info(f"🔧 HELPER ROW DETECTED [Row {sheet_row_counter+1}]: WR={wr_key_for_diag}, Helper={helper_name}, Dept={row_data['__helper_dept']}, Job={row_data['__helper_job']}")
                            else:
                                row_data['__is_helper_row'] = False

                            # Helper #2 row detection (Phase 14, D-14-04):
                            # slot-shifted sibling of the Helper #1 block
                            # above, never merged into it. See
                            # _detect_helper2_row's docstring for the
                            # deliberate normalize_helper_value deviation.
                            if _detect_helper2_row(
                                row_data,
                                sheet_has_helper2_columns=sheet_has_helper2_columns,
                                units_completed_checked=units_completed_checked,
                            ):
                                sheet_helper2_qualified_seen = True

                            # Direct column-based foreman assignment
                            effective_user = None
                            assignment_method = None
                            # Use Foreman Assigned? column, fallback to Foreman column
                            foreman_assigned = row_data.get('Foreman Assigned?')
                            if foreman_assigned:
                                # Use the value directly (could be email, name, or text)
                                effective_user = str(foreman_assigned).strip()
                                assignment_method = 'FOREMAN_ASSIGNED'
                            else:
                                # Fallback to primary Foreman text if available (defensive str() conversion to prevent float errors)
                                foreman_val = row_data.get('Foreman')
                                primary_foreman_text = str(foreman_val).strip() if foreman_val else ''
                                if primary_foreman_text:
                                    effective_user = primary_foreman_text
                                    assignment_method = 'FOREMAN_COLUMN'
                                else:
                                    effective_user = 'Unknown Foreman'
                                    assignment_method = 'NO_FOREMAN'
                            
                            if sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                                logging.info(f"📋 Foreman Assignment: Using '{effective_user}' ({assignment_method})")
                            
                            # Store effective user and method for grouping
                            row_data['__effective_user'] = effective_user
                            row_data['__assignment_method'] = assignment_method
                            
                            # VAC Crew row-level detection (mirrors helper pattern)
                            # A row is VAC Crew when: VAC Crew Helping? is non-blank AND
                            # Vac Crew Completed Unit? checkbox is checked.
                            # This is column-presence-driven — only sheets with these columns
                            # can produce VAC Crew rows, no sheet-level ID tagging needed.
                            is_vac_crew_row = False
                            if sheet_has_vac_crew_columns:
                                vac_crew_helping_val = row_data.get('VAC Crew Helping?')
                                vac_crew_name = str(vac_crew_helping_val).strip() if vac_crew_helping_val else ''
                                vac_crew_completed = row_data.get('Vac Crew Completed Unit?')
                                vac_crew_completed_checked = is_checked(vac_crew_completed)
                                is_vac_crew_row = bool(vac_crew_name and vac_crew_completed_checked and units_completed_checked)
                                
                                if FILTER_DIAGNOSTICS and sheet_row_counter < DEBUG_ESSENTIAL_ROWS:
                                    logging.info(f"🚐 VAC Crew detection for row {sheet_row_counter+1}:")
                                    logging.info(f"   VAC Crew Helping?: '{vac_crew_helping_val}' -> name='{vac_crew_name}'")
                                    logging.info(f"   Vac Crew Completed Unit?: {vac_crew_completed} -> checked={vac_crew_completed_checked}")
                                    logging.info(f"   is_vac_crew_row: {is_vac_crew_row}")
                                
                                if is_vac_crew_row:
                                    vac_crew_dept_val = row_data.get('VAC Crew Dept #')
                                    vac_crew_job_val = row_data.get('Vac Crew Job #')
                                    row_data['__vac_crew_name'] = vac_crew_name
                                    row_data['__vac_crew_dept'] = str(vac_crew_dept_val).strip() if vac_crew_dept_val else ''
                                    row_data['__vac_crew_job'] = str(vac_crew_job_val).strip() if vac_crew_job_val else ''
                                    vac_crew_email_val = row_data.get('Vac Crew Email Address')
                                    row_data['__vac_crew_email'] = str(vac_crew_email_val).strip() if vac_crew_email_val else ''
                                    if FILTER_DIAGNOSTICS and sheet_row_counter < 10:
                                        logging.info(f"🚐 VAC CREW ROW DETECTED [Row {sheet_row_counter+1}]: WR={wr_key_for_diag}, Name={vac_crew_name}, Dept={row_data['__vac_crew_dept']}, Job={row_data['__vac_crew_job']}")
                            
                            row_data['__is_vac_crew'] = is_vac_crew_row
                            row_data['__is_subcontractor'] = is_subcontractor_sheet

                            sheet_rows.append(row_data)
                            sheet_exclusion_counts['accepted'] += 1
                        else:
                            # Increment specific exclusion reasons (first matching reason recorded)
                            if not work_request:
                                sheet_exclusion_counts['missing_work_request'] += 1
                                if wr_key_for_diag:
                                    sheet_wr_exclusion_reasons[wr_key_for_diag]['missing_work_request'] += 1
                            elif not weekly_date:
                                sheet_exclusion_counts['missing_weekly_reference_logged_date'] += 1
                                if wr_key_for_diag:
                                    sheet_wr_exclusion_reasons[wr_key_for_diag]['missing_weekly_reference_logged_date'] += 1
                            elif not units_completed_checked:
                                sheet_exclusion_counts['units_not_completed'] += 1
                                if wr_key_for_diag:
                                    sheet_wr_exclusion_reasons[wr_key_for_diag]['units_not_completed'] += 1
                            elif not has_price:
                                sheet_exclusion_counts['price_missing_or_zero'] += 1
                                if wr_key_for_diag:
                                    sheet_wr_exclusion_reasons[wr_key_for_diag]['price_missing_or_zero'] += 1
                                # Row-level visibility: surface drops that
                                # otherwise look "correct" to operators —
                                # specifically VAC crew / helper rows whose
                                # only missing piece is a zero or blank
                                # SmartSheet price. These previously
                                # disappeared into the per-sheet counter
                                # with no per-row log, which is why VAC
                                # crew / helping-foreman Excel files could
                                # silently fail to generate even after
                                # RESET_HASH_HISTORY.
                                _vc_helping = str(row_data.get('VAC Crew Helping?') or '').strip()
                                _vc_completed = is_checked(row_data.get('Vac Crew Completed Unit?'))
                                _fh_helping = str(row_data.get('Foreman Helping?') or '').strip()
                                _fh_completed = is_checked(row_data.get('Helping Foreman Completed Unit?'))
                                # Phase 14 Plan 07: fold the Helper #2
                                # slot into the same diagnostic --
                                # normalize_helper_value (not bare
                                # str().strip()) mirrors
                                # _detect_helper2_row's fabricated-claim
                                # guard (D-14-04/D-14-05) so a blank/NA/
                                # formula-error Helper #2 claim is never
                                # counted as "specialized" here either.
                                _fh2_helping = normalize_helper_value(
                                    row_data.get('Foreman Helping? #2')
                                )
                                _fh2_completed = is_checked(
                                    row_data.get('Helping Foreman #2 Completed Unit?')
                                )
                                _is_specialized = (
                                    (bool(_vc_helping) and _vc_completed)
                                    or (bool(_fh_helping) and _fh_completed)
                                    or (bool(_fh2_helping) and _fh2_completed)
                                )
                                if _is_specialized:
                                    _variant_tag = 'VAC crew' if (_vc_helping and _vc_completed) else 'helper'
                                    # Only point operators at the per-sheet
                                    # "Rate recalc summary" WARNING when that
                                    # summary will actually contain this row:
                                    # the summary is emitted only when at
                                    # least one row in the sheet has outcome
                                    # 'missing_rate', so the note is valid
                                    # exactly when this row's outcome is
                                    # 'missing_rate'. For other outcomes
                                    # ('invalid_quantity', 'zero_rate', or
                                    # recalc-bypassed rows where
                                    # RATE_CUTOFF_DATE is unset, pre-cutoff,
                                    # Snapshot Date blank, or subcontractor
                                    # sheet), skip the breadcrumb so we
                                    # don't send operators hunting for a
                                    # summary line that isn't there.
                                    if _rate_recalc_ran_for_row and _recalc_outcome == 'missing_rate':
                                        _via_txt = (
                                            ' via Weekly-Ref-Date fallback'
                                            if _recalc_via_fallback else ''
                                        )
                                        _recalc_note = (
                                            f" Rate recalc ran{_via_txt} and reported no matching new-contract rate for this CU; "
                                            "see 'Rate recalc summary' WARNING on this sheet for the full CU list."
                                        )
                                    elif (
                                        not _rate_recalc_ran_for_row
                                        and RATE_CUTOFF_DATE
                                        and not RATE_RECALC_WEEKLY_FALLBACK
                                        # The Weekly-Ref-Date-fallback note
                                        # is only valid when recalc was
                                        # genuinely eligible to run on this
                                        # sheet. Original-contract folder
                                        # sheets skip recalc by design
                                        # (Smartsheet-native pricing is
                                        # authoritative), so enabling the
                                        # fallback env var would not change
                                        # anything on those sheets.
                                        and not _skip_recalc_original_contract
                                        # Use the same parser the recalc
                                        # gate uses so an unparseable
                                        # Snapshot Date (treated as blank
                                        # by _resolve_rate_recalc_cutoff_date)
                                        # triggers this note too — raw
                                        # truthiness would miss it and
                                        # leave operators chasing a
                                        # missing-rate explanation that
                                        # doesn't apply.
                                        and excel_serial_to_date(
                                            row_data.get('Snapshot Date')
                                        ) is None
                                        # Only advise enabling the
                                        # fallback when doing so would
                                        # actually rescue the row —
                                        # i.e. the Weekly Reference
                                        # Logged Date parses AND is
                                        # >= RATE_CUTOFF_DATE. For rows
                                        # whose weekly date is blank /
                                        # unparseable / pre-cutoff,
                                        # enabling the env var wouldn't
                                        # change anything, and the
                                        # message would send operators
                                        # on a false lead.
                                        and _weekly_would_trigger_fallback(
                                            row_data.get('Weekly Reference Logged Date'),
                                            RATE_CUTOFF_DATE,
                                        )
                                    ):
                                        # Snapshot Date is blank or
                                        # unparseable, Weekly Reference
                                        # Logged Date IS post-cutoff,
                                        # and the fallback is disabled.
                                        # Enabling RATE_RECALC_WEEKLY_FALLBACK
                                        # would genuinely rescue this
                                        # row — tell operators so they
                                        # don't hunt the CU in
                                        # NEW_RATES_CSV instead.
                                        _recalc_note = (
                                            " Rate recalc skipped because Snapshot Date is blank or unparseable "
                                            "and RATE_RECALC_WEEKLY_FALLBACK is disabled; Weekly Reference Logged "
                                            "Date is >= RATE_CUTOFF_DATE so setting the env var to '1' (default) "
                                            "would let this row get priced from the new-contract rates table."
                                        )
                                    else:
                                        _recalc_note = ""
                                    logging.warning(
                                        f"⚠️ Dropped {_variant_tag} row (price missing or zero): "
                                        f"WR={wr_key_for_diag}, Weekly={weekly_date}, "
                                        f"Snapshot={row_data.get('Snapshot Date') or '<blank>'}, "
                                        f"CU={_resolve_cu_code(row_data) or '<blank>'}, "
                                        f"Qty={row_data.get('Quantity') or '<blank>'}, "
                                        f"SmartSheet price={row_data.get('Units Total Price') or '<blank>'}. "
                                        f"Row has VAC/helper criteria checked but Units Total Price is zero/blank."
                                        f"{_recalc_note}"
                                    )

                    sheet_row_counter += 1

                # Phase 14 Plan 07 (D-14-02): the eligible-source-with-
                # no-qualifying-completion condition -- capability was
                # present (sheet_has_helper2_columns) but no row this
                # run satisfied the Helper #2 completion criteria. Kept
                # distinct from helper2_capability_unavailable (logged
                # once per sheet above, only when capability is
                # ABSENT) so operators can tell "nothing to detect
                # here" apart from "this sheet doesn't support Helper
                # #2 yet".
                if sheet_has_helper2_columns and not sheet_helper2_qualified_seen:
                    logging.info(
                        f"ℹ️ helper2_no_qualifying_completion: {source['name']} "
                        "has Helper #2 capability but no row qualified as a "
                        "Helper #2 completion this run"
                    )

                sentry_add_breadcrumb("sheet_processing", f"Processed sheet {source['name']}", data={
                    "sheet_id": source['id'],
                    "rows_in_sheet": len(sheet.rows) if sheet.rows else 0,
                    "accepted_so_far": sheet_exclusion_counts['accepted'],
                    "is_subcontractor": is_subcontractor_sheet,
                })

                # Per-sheet summary of post-cutoff rate-recalc outcomes.
                # A non-zero 'skipped' count means rows qualified by
                # Snapshot Date but the new rates table could not price
                # them, so they kept their SmartSheet price. This is the
                # signal operators need to investigate missing entries
                # in NEW_RATES_CSV (common on VAC crew specialized work
                # like vacuum switches, softswitches, switched banks).
                # Suppress the summary entirely on sheets where the
                # original-contract skip fired — every counter is zero by
                # construction, so the summary would be noise. The
                # single "🛡️ Skipping Python rate recalc…" info log
                # emitted at the start of _fetch_and_process_sheet is
                # the authoritative per-sheet signal here.
                if (
                    RATE_CUTOFF_DATE
                    and _rate_new_primary
                    and not _skip_recalc_original_contract
                ):
                    skipped = sheet_rate_recalc_counts['skipped']
                    recalculated = sheet_rate_recalc_counts['recalculated']
                    fallback_applied = sheet_rate_recalc_counts['fallback_applied']
                    _fallback_suffix = (
                        f" ({fallback_applied} via Weekly-Ref-Date fallback)"
                        if fallback_applied else ""
                    )
                    if skipped:
                        top_cus = ', '.join(f"{cu}×{cnt}" for cu, cnt in sheet_rate_recalc_skipped_cus.most_common(10))
                        logging.warning(
                            f"⚠️ Rate recalc summary for {source['name']}: "
                            f"{recalculated} recalculated, {skipped} skipped{_fallback_suffix} "
                            f"(post-cutoff rows that kept SmartSheet price because no matching "
                            f"new-contract rate was found). Top CUs: {top_cus}"
                        )
                    elif recalculated:
                        logging.info(
                            f"📊 Rate recalc summary for {source['name']}: "
                            f"{recalculated} rows recalculated, 0 skipped{_fallback_suffix}"
                        )
                    elif fallback_applied:
                        # Fallback ran but every row hit a non-reportable
                        # outcome (invalid_quantity / zero_rate / etc.).
                        # Without this branch the new fallback_applied
                        # counter would be completely invisible in the
                        # logs for those runs — operators would have no
                        # visibility into whether the Weekly-Ref-Date
                        # fallback ever fired.
                        logging.info(
                            f"📊 Rate recalc summary for {source['name']}: "
                            f"0 recalculated, 0 skipped{_fallback_suffix}"
                        )

            except Exception as e:
                # Mid-sheet failure: sheet_rows may hold a PARTIAL set of
                # rows processed before this point -- they are still
                # returned/merged (legacy contract), so record the sheet
                # as not-fully-read for the deep-run reconciliation.
                failed_sheet_ids.append(source.get('id'))
                if _is_auth_api_error(e):
                    auth_error_sheet_ids.append(source.get('id'))
                    logging.warning(f"Error processing sheet {source['id']}: {e}")
                elif not final_attempt:
                    logging.warning(
                        f"Error processing sheet {source['id']} "
                        f"(will be tried once more): {e}"
                    )
                else:
                    with sheet_error_scope():
                        logging.error(
                            f"Error processing sheet {source['id']}: {e}")
                    sentry_capture_with_context(
                        exception=e,
                        context_name="sheet_processing_error",
                        context_data={
                            "sheet_id": source['id'],
                            "sheet_name": source.get('name', 'Unknown'),
                            "rows_processed": sheet_row_counter,
                            "error_type": type(e).__name__,
                            "error_message": _redact_exception_message(e),
                        },
                        tags={"error_location": "sheet_row_processing", "sheet_id": source['id']},
                        fingerprint=["sheet-processing", str(source['id']), type(e).__name__]
                    )
            
        except Exception as e:
            failed_sheet_ids.append(source.get('id'))
            if _is_auth_api_error(e):
                auth_error_sheet_ids.append(source.get('id'))
                logging.warning(f"Could not process Sheet ID {source.get('id', 'N/A')}: {e}")
            elif not final_attempt:
                logging.warning(
                    f"Could not process Sheet ID {source.get('id', 'N/A')} "
                    f"(will be tried once more): {e}"
                )
            else:
                with sheet_error_scope():
                    logging.error(
                        "Could not process Sheet ID "
                        f"{source.get('id', 'N/A')}: {e}")
                sentry_capture_with_context(
                    exception=e,
                    context_name="sheet_access_error",
                    context_data={
                        "sheet_id": source.get('id', 'N/A'),
                        "sheet_name": source.get('name', 'Unknown'),
                        "error_type": type(e).__name__,
                        "error_message": _redact_exception_message(e),
                    },
                    tags={"error_location": "sheet_access", "sheet_id": str(source.get('id', 'N/A'))},
                    fingerprint=["sheet-access", str(source.get('id', 'N/A')), type(e).__name__]
                )

        return (sheet_rows, sheet_exclusion_counts, sheet_foreman_counts, sheet_wr_exclusion_reasons, sheet_row_counter)

    # Parallel sheet fetching: submit all sources to ThreadPoolExecutor
    logging.info(f"🚀 Starting parallel data fetch with {PARALLEL_WORKERS} workers for {len(source_sheets)} sheets...")
    _fetch_start = datetime.datetime.now()
    def _merge_sheet_result(result):
        """Merge one sheet's rows and counters into this call's totals."""
        nonlocal global_row_counter
        sheet_rows, sheet_exc, sheet_fc, sheet_wr_exc, sheet_rc = result
        merged_rows.extend(sheet_rows)
        for k in exclusion_counts:
            exclusion_counts[k] += sheet_exc[k]
        for wr_key, ctr in sheet_fc.items():
            foreman_raw_counts[wr_key] += ctr
        for wr_key, ctr in sheet_wr_exc.items():
            wr_exclusion_reasons[wr_key] += ctr
        global_row_counter += sheet_rc

    def _run_fetch_pass(sources, final_attempt):
        """Read *sources* in parallel; merge clean reads, return the rest.

        Returns ``[(source, result | None), ...]`` for every source whose
        read did not complete cleanly. Their rows are NOT merged here, so a
        partial first read can never be counted twice.
        """
        unclean = []
        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as executor:
            futures = {
                executor.submit(
                    _fetch_and_process_sheet, source, final_attempt
                ): source
                for source in sources
            }
            for i, future in enumerate(as_completed(futures), 1):
                source = futures[future]
                name = source.get('name', 'unknown')
                try:
                    result = future.result()
                except Exception as e:
                    failed_sheet_ids.append(source.get('id'))
                    unclean.append((source, None))
                    with sheet_error_scope():
                        logging.log(
                            logging.ERROR if final_attempt
                            else logging.WARNING,
                            f"   ⚠️ [{i}/{len(futures)}] Sheet worker "
                            f"failed for {name}: {e}",
                        )
                    continue
                if source.get('id') in failed_sheet_ids:
                    unclean.append((source, result))
                else:
                    _merge_sheet_result(result)
                logging.info(
                    f"   📋 [{i}/{len(futures)}] Fetched "
                    f"{result[1]['accepted']} rows from {name} "
                    f"({result[4]} total processed)"
                )
        return unclean

    _unclean = _run_fetch_pass(source_sheets, final_attempt=False)
    if _unclean:
        # Second try, once every other sheet is done: a sheet that failed
        # during a short Smartsheet problem usually reads cleanly by now.
        # The failure lists are rebuilt from this pass alone, so only a
        # sheet that failed BOTH tries is reported as failed. Costs no
        # Smartsheet call when every sheet read cleanly.
        logging.warning(
            f"🔁 {len(_unclean)} source sheet(s) did not read cleanly; "
            "trying them once more before continuing..."
        )
        _first_results = {id(source): result for source, result in _unclean}
        _first_over_limit = set(over_limit_failed_sheet_ids)
        _first_auth_errors = set(auth_error_sheet_ids)
        failed_sheet_ids.clear()
        auth_error_sheet_ids.clear()
        over_limit_failed_sheet_ids.clear()
        _still_unclean = _run_fetch_pass(
            [source for source, _ in _unclean], final_attempt=True
        )
        # An over-limit sheet still unread must stop the run (raise below)
        # even if its second try failed with a different error.
        over_limit_failed_sheet_ids.extend(
            source.get('id') for source, _ in _still_unclean
            if source.get('id') in _first_over_limit
        )
        # Same for a 401/403: a sheet still unread keeps that diagnosis
        # even if its second try failed with a different error.
        auth_error_sheet_ids.extend(
            source.get('id') for source, _ in _still_unclean
            if source.get('id') in _first_auth_errors
        )
        for source, result in _still_unclean:
            # Partial rows are still merged (legacy contract; the hold in
            # pipeline.failed_sheet_hold keeps them out of billing files).
            # Only one of the two tries is kept, never both.
            kept = max(
                (
                    r for r in (_first_results[id(source)], result)
                    if r is not None
                ),
                key=lambda r: len(r[0]),
                default=None,
            )
            if kept is not None:
                _merge_sheet_result(kept)
            # Its version must not mark this sheet as "read" for the next
            # run (sheet_registry.last_sheet_version).
            with _LAST_SHEET_VERSIONS_LOCK:
                _LAST_SHEET_VERSIONS.pop(source.get('id'), None)
        logging.warning(
            f"🔁 Second try: {len(_unclean) - len(_still_unclean)} of "
            f"{len(_unclean)} source sheet(s) recovered"
        )
    # Greptile P1 (PR #353): publish the not-fully-read sheet set for this
    # call (consumed by the deep-run deletion reconciliation via
    # get_last_full_read_failed_sheet_ids()).
    with _LAST_FULL_READ_FAILED_LOCK:
        _LAST_FULL_READ_FAILED_SHEET_IDS.clear()
        _LAST_FULL_READ_FAILED_SHEET_IDS.update(
            sid for sid in failed_sheet_ids if sid is not None
        )
    if failed_sheet_ids:
        logging.warning(
            f"⚠️ {len(set(failed_sheet_ids))} source sheet(s) did not read "
            "cleanly this call (partial or failed) -- excluded from any "
            "deletion reconciliation this run."
        )
    # Greptile P1 (PR #463): before the paged fallback an over-limit
    # sheet stopped the run in discovery. Dropping it here instead
    # would let a Work Request shared with other sheets be regenerated
    # (or purged) without that sheet's billing rows, so a failed paged
    # read stops the run before the caller reaches purge / generation.
    if over_limit_failed_sheet_ids:
        _over_limit_ids = ", ".join(
            str(sid) for sid in sorted(
                set(over_limit_failed_sheet_ids), key=str))
        raise RuntimeError(
            "Over-cell-limit source sheet(s) could not be read in pages "
            f"(sheet ID {_over_limit_ids}); aborting instead of "
            "continuing with incomplete billing input. Re-run, or bring "
            "the sheet under Smartsheet's cell limit (archive rows or "
            "delete unused columns)."
        )
    _fetch_elapsed = (datetime.datetime.now() - _fetch_start).total_seconds()
    logging.info(f"⚡ Data fetch complete: {len(merged_rows)} valid rows in {_fetch_elapsed:.1f}s (parallel w/{PARALLEL_WORKERS} workers)")
    
    # HELPER DETECTION SUMMARY LOGGING
    helper_row_count = sum(1 for r in merged_rows if r.get('__is_helper_row', False))
    if helper_row_count > 0:
        logging.info(f"🔧 HELPER DETECTION SUMMARY: {helper_row_count} helper rows detected out of {len(merged_rows)} total valid rows ({helper_row_count/len(merged_rows)*100:.1f}%)")
        # Log sample helper rows for verification
        sample_helpers = [r for r in merged_rows if r.get('__is_helper_row', False)][:5]
        for idx, helper in enumerate(sample_helpers, 1):
            logging.info(f"   Sample Helper {idx}: WR={helper.get('Work Request #')}, Helper={helper.get('__helper_foreman')}, Dept={helper.get('__helper_dept')}, Job={helper.get('__helper_job')}")
    else:
        logging.warning(f"⚠️ HELPER DETECTION SUMMARY: No helper rows detected in {len(merged_rows)} valid rows - check if helper columns exist and criteria are met")
    
    if FILTER_DIAGNOSTICS:
        total_excluded = sum(v for k,v in exclusion_counts.items() if k != 'accepted')
        logging.info("🧪 FILTER DIAGNOSTICS:")
        for k,v in exclusion_counts.items():
            logging.info(f"   {k}: {v}")
        logging.info(f"   total_excluded: {total_excluded}")
    if FOREMAN_DIAGNOSTICS and foreman_raw_counts:
        logging.info("🧪 FOREMAN DIAGNOSTICS (first 25 WRs):")
        for wr_key, ctr in list(foreman_raw_counts.items())[:25]:
            top = ctr.most_common(5)
            excl = wr_exclusion_reasons.get(wr_key, {})
            logging.info(f"   WR {wr_key}: {sum(ctr.values())} rows seen, foremen(top5)={top}; exclusions={dict(excl)}")

    if merged_rows:
        logging.info(f"✅ UPDATED FILTERING SUCCESS: Found {len(merged_rows)} rows (Work Request # + Weekly Reference Logged Date + Units Completed? + Units Total Price exists required)")
        logging.info("🎯 Change detection ACTIVE: Existing attachment with matching data hash will skip regeneration & upload")
    else:
        logging.warning("⚠️ No valid rows found with updated filtering (missing Work Request #, Weekly Reference Logged Date, Units Completed?, or Units Total Price)")

    # 2026-08-05 incident: every one of the 113 source sheets returned
    # 403 and the run failed with the generic "No valid data rows
    # found" — the real cause (revoked token / removed sharing) was
    # invisible without reading 113 per-sheet error lines. Surface an
    # actionable authorization diagnosis whenever auth errors occurred
    # (Copilot review, PR #297: the aggregate summary must emit even
    # when other sheets returned rows, otherwise a 5-of-113 partial
    # authorization loss hides in scattered per-sheet errors). Total
    # auth failure with zero rows raises directly — the caller raises
    # on the empty list anyway, so the run outcome is unchanged and
    # only the message improves.
    if auth_error_sheet_ids:
        # Compare distinct-to-distinct (Codex review, PR #297): the
        # accumulator appends once per source ENTRY while discovery can
        # legitimately seed duplicate sheet IDs, so measuring the raise
        # condition against len(source_sheets) would let an
        # every-sheet-403 run slip into the partial branch and die with
        # the generic zero-rows message instead of this diagnosis.
        distinct_auth_failures = len(set(auth_error_sheet_ids))
        distinct_source_count = len({s.get('id') for s in source_sheets})
        if not merged_rows and distinct_auth_failures >= distinct_source_count:
            raise Exception(
                f"Smartsheet authorization failure: all "
                f"{distinct_source_count} source sheets returned 401/403. "
                f"The SMARTSHEET_API_TOKEN is likely revoked/expired, or "
                f"sheet sharing for the token's account was removed. Rotate "
                f"the token secret (GitHub Actions → SMARTSHEET_API_TOKEN) "
                f"or restore sharing, then re-run."
            )
        with sheet_error_scope():  # this frame holds every row read
            logging.error(
                f"🔐 {distinct_auth_failures} of {distinct_source_count} "
                f"source sheets failed with 401/403 (authorization) — check "
                f"token scopes / sheet sharing for those sheets."
            )

    return merged_rows
