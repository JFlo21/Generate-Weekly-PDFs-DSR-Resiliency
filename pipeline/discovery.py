"""pipeline.discovery — Smartsheet source-sheet discovery (Phase 09 W3).

Owns the three runtime-rebound live-proxy globals delegated from the
``generate_weekly_pdfs`` facade via PEP-562 ``__getattr__`` (D-01):

    SUBCONTRACTOR_SHEET_IDS      (set)
    _FOLDER_DISCOVERED_SUB_IDS   (set[int])
    _FOLDER_DISCOVERED_ORIG_IDS  (set[int])

GUARD: these three names MUST NOT be added to the facade's static
``from pipeline.discovery import ...`` block — doing so binds the pre-run
value and shadows ``__getattr__``, re-introducing the stale-read bug that
silently mis-classifies subcontractor vs original-contract billing
(RESEARCH Pitfall 1). ``discover_source_sheets`` rebinds
``SUBCONTRACTOR_SHEET_IDS`` (= ... | ...) and the two ``_FOLDER_DISCOVERED_*``
sets on each run; the facade always fetches the current binding.

Nested defs inside ``discover_source_sheets`` (``_validate_single_sheet``,
``_get_sample_rows``, ``_extract_col_samples``) are CLOSURES — they stay
nested (Pitfall 7), never hoisted to module level.

Symbols relocated from ``generate_weekly_pdfs.py`` (W3):
  discover_folder_sheets, _title, _normalize_column_title_for_vac_crew,
  discover_source_sheets,
  SUBCONTRACTOR_SHEET_IDS, _FOLDER_DISCOVERED_SUB_IDS, _FOLDER_DISCOVERED_ORIG_IDS
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import sentry_sdk

from pipeline import foreman_notes as _fn
from pipeline.config import (
    PARALLEL_WORKERS_DISCOVERY,
    _parse_sheet_ids,
)
from pipeline.observability import (
    sentry_add_breadcrumb,
    sentry_capture_sheet_drop,
    sentry_capture_sheet_over_cell_limit,
)
from pipeline.retry import (
    CELL_LIMIT,
    is_cell_limit_error,
    smartsheet_call_with_retry,
)
from pipeline_memory.reader import get_sheet_watermarks

logger = logging.getLogger(__name__)

# ── Live-proxy globals (D-01) — served to the facade via __getattr__ ─────────
# GUARD: do NOT statically re-export these from the facade (see module docstring).
SUBCONTRACTOR_SHEET_IDS = set(_parse_sheet_ids(os.getenv('SUBCONTRACTOR_SHEET_IDS', '')))
# Module-level sets populated at runtime by discover_folder_sheets()
_FOLDER_DISCOVERED_SUB_IDS: set[int] = set()
_FOLDER_DISCOVERED_ORIG_IDS: set[int] = set()

# Mapping-schema marker (Phase 14 Plan 07, D-14-10-APPLIED): the value
# written to ``pipeline_memory.sheet_registry.mapping_schema`` whenever a
# sheet's ``column_mapping`` came from a full validation generated with
# THIS marker's synonym set. Checked as the sixth admission condition in
# ``_build_discovery_skip_index`` below -- a null or stale stored marker
# means the mapping predates this marker (or an earlier synonym
# generation) and is therefore not admissible from cache; that sheet
# takes exactly one full validation, after which the upsert
# (``pipeline_memory/writer.py::upsert_sheet_registry``) writes the
# current value and the sheet is admitted again on the next run.
# Bumping this constant is the mechanism a future synonym addition uses
# to force exactly one more revalidation across every sheet.
#
# Phase 15 (D-15-08): the ``+fn1`` suffix is appended by
# ``foreman_notes.mapping_schema_marker`` ONLY when the Phase 15 effective
# scope is not off (the 'Foreman Notes' synonym is then active). With the
# scope off the marker is exactly ``helper2-v1``, so off-state stored
# mappings stay admissible and production behaviour is unchanged; with it
# on, a sheet whose stored mapping lacks the notes column takes one full
# validation instead of being admitted from cache.
MAPPING_SCHEMA_MARKER = _fn.mapping_schema_marker("helper2-v1")

# Phase 14 Plan 13 (O-14-E): the sheet ids ADMITTED from the discovery
# skip index on the most recent ``discover_source_sheets`` call -- i.e. the
# sheets that did NOT take a full validation this run. Mirrors
# ``pipeline/fetch.py::get_last_sheet_versions``. ``pipeline/orchestrate.py``
# reads it to derive ``upsert_sheet_registry``'s ``mapping_schema_by_sheet``
# (a marker is written only for a sheet that was fully validated). Written
# once, on the main thread, after the discovery executor has joined, so no
# lock is needed; reset at the top of every ``discover_source_sheets`` call.
_LAST_DISCOVERY_SKIP_SIDS: set[int] = set()


def _set_last_discovery_skip_sids(sids: Iterable[int]) -> None:
    global _LAST_DISCOVERY_SKIP_SIDS
    _LAST_DISCOVERY_SKIP_SIDS = set(sids)


def get_last_discovery_skip_sids() -> set[int]:
    """Return a defensive copy of the sheet ids admitted from the
    registry skip index during the most recent ``discover_source_sheets``
    call. Empty before the first call this run."""
    return set(_LAST_DISCOVERY_SKIP_SIDS)


def discover_folder_sheets(client, folder_ids: list[int], label: str) -> set[int]:
    """Discover all sheet IDs inside the given Smartsheet folders (recursively including subfolders).

    Args:
        client: Authenticated Smartsheet client instance.
        folder_ids: List of Smartsheet folder IDs to enumerate.
        label: Human-readable label for logging (e.g. 'subcontractor', 'original contract').

    Returns:
        Set of sheet IDs found across all folders and their subfolders.
    """
    discovered: set[int] = set()
    if not folder_ids:
        return discovered

    def _fetch_folder_recursive(fid, depth=0, max_depth=5):
        """Fetch sheets from a single folder, recursing into subfolders."""
        if depth > max_depth:
            logging.warning(f"⚠️ Max folder recursion depth ({max_depth}) reached for {label} folder {fid}")
            return set()
        try:
            with sentry_sdk.start_span(op="smartsheet.api", name=f"Get folder {fid} ({label} depth={depth})") as span:
                from smartsheet.models.sheet import Sheet as _SmartsheetSheet
                from smartsheet.models.folder import Folder as _SmartsheetFolder
                sheets: list = []
                subfolders: list = []
                last_key = None
                # Safety caps: guard against a misbehaving API that perpetually
                # returns a non-falsy or repeated last_key, which would otherwise
                # create a large API burst (amplifying Smartsheet 300 req/min limits).
                max_pages = 100
                pages_fetched = 0
                page_start_time = time.monotonic()
                seen_last_keys: set = set()
                for _page_num in range(max_pages):
                    page = smartsheet_call_with_retry(
                        client.Folders.get_folder_children,
                        fid,
                        children_resource_types=["sheets", "folders"],
                        last_key=last_key,
                        label=f"folder children {fid}",
                    )
                    pages_fetched += 1
                    for item in getattr(page, 'data', None) or []:
                        if isinstance(item, _SmartsheetSheet):
                            sheets.append(item)
                        elif isinstance(item, _SmartsheetFolder):
                            subfolders.append(item)
                    next_last_key = getattr(page, 'last_key', None)
                    if not next_last_key:
                        break
                    if next_last_key in seen_last_keys:
                        elapsed = time.monotonic() - page_start_time
                        logging.warning(
                            f"⚠️ Repeated pagination token detected for {label} folder {fid}; "
                            f"stopping after {pages_fetched} page(s) in {elapsed:.2f}s "
                            f"with {len(sheets)} sheet(s)"
                        )
                        break
                    seen_last_keys.add(next_last_key)
                    last_key = next_last_key
                else:
                    elapsed = time.monotonic() - page_start_time
                    logging.warning(
                        f"⚠️ Pagination safety cap ({max_pages}) reached for {label} folder {fid}; "
                        f"stopping after {pages_fetched} page(s) in {elapsed:.2f}s "
                        f"with {len(sheets)} sheet(s)"
                    )
                ids = {s.id for s in sheets}
                span.set_data("folder_id", fid)
                span.set_data("sheets_found", len(sheets))
                span.set_data("depth", depth)
            logging.info(f"{'  ' * depth}📂 Folder {fid} ({label}): found {len(sheets)} direct sheet(s)")
            # Recurse into subfolders to discover ALL sheets in the hierarchy
            for subfolder in subfolders:
                sub_id = subfolder.id
                sub_ids = _fetch_folder_recursive(sub_id, depth + 1, max_depth)
                if sub_ids:
                    logging.info(f"{'  ' * (depth + 1)}📁 Subfolder {sub_id}: contributed {len(sub_ids)} sheet(s)")
                ids |= sub_ids

            return ids
        except Exception as e:
            logging.warning(f"⚠️ Could not read {label} folder {fid}: {e}")
            sentry_add_breadcrumb("folder_discovery", f"Failed to read folder {fid}", level="error", data={
                "folder_id": fid, "label": label, "depth": depth, "error": str(e)[:200],
            })
            return set()

    with ThreadPoolExecutor(max_workers=min(len(folder_ids), PARALLEL_WORKERS_DISCOVERY)) as executor:
        for ids in executor.map(lambda fid: _fetch_folder_recursive(fid), folder_ids):
            discovered |= ids

    logging.info(f"📂 Total {label} folder discovery (recursive): {len(discovered)} unique sheet(s)")
    return discovered


def _title(t):
    return (t or "").strip().lower()


# Share of Smartsheet's cell limit at which discovery starts warning.
_CELL_CAPACITY_WARN_RATIO = 0.90


def _warn_sheet_cell_capacity(
    sid: Any, sheet: Any, *, paged: bool = False,
) -> None:
    """Log a WARNING when a source sheet nears or passes the cell limit.

    Cells are rows x columns, counted empty or not. Past
    ``CELL_LIMIT`` Smartsheet refuses unpaged reads (the 2026-12
    outage), so operators need the warning before that point. Uses
    only ``total_row_count`` and the column count from the validation
    response already in hand: no extra API call, no row data. A
    response without usable counts logs nothing. ``paged`` says the
    validation read needed the paged fallback; only then does the
    over-limit line say the sheet is read in pages.
    """
    total_rows = getattr(sheet, 'total_row_count', None)
    try:
        column_count = len(sheet.columns)
    except (AttributeError, TypeError):
        return
    if (
        not isinstance(total_rows, int)
        or isinstance(total_rows, bool)
        or column_count <= 0
    ):
        return
    cells = total_rows * column_count
    if cells < CELL_LIMIT * _CELL_CAPACITY_WARN_RATIO:
        return
    name = getattr(sheet, 'name', None) or 'unknown'
    share = cells / CELL_LIMIT
    detail = (
        f"{name} (ID {sid}): {total_rows:,} rows x {column_count} "
        f"columns = {cells:,} cells, {share:.1%} of Smartsheet's "
        f"{CELL_LIMIT:,}-cell limit"
    )
    if cells > CELL_LIMIT:
        how = (
            "Read in pages this run; archive" if paged else "Archive"
        )
        logging.warning(
            f"🧱 Sheet over cell limit: {detail}. {how} rows or "
            "delete unused columns on the sheet."
        )
    else:
        logging.warning(
            f"🧱 Sheet near cell limit: {detail}. Archive rows or "
            "delete unused columns before it is reached."
        )


def _normalize_column_title_for_vac_crew(t):
    """Normalize a Smartsheet column title for fuzzy VAC Crew matching.

    Lowercases, canonicalises hyphenated (``vac-crew``) and joined-word
    (``vaccrew``) variants into the ``vac crew`` token, collapses runs of
    whitespace to a single space, and strips decorative trailing ``?`` or
    ``#`` (with optional surrounding spaces) so that operator-introduced
    variants like ``'Vac Crew Helping ?'``, ``'VAC CREW Helping?'``,
    ``'vac  crew helping'``, ``'Vac-Crew Helping?'``, ``'VacCrew Dept#'``
    or ``'Vac Crew Dept#'`` collapse to the same key as the canonical
    ``'VAC Crew Helping?'`` / ``'VAC Crew Dept #'``. Scoped intentionally
    narrow — only used by the VAC Crew fuzzy fallback in
    ``_validate_single_sheet`` — so primary/helper exact-match behaviour
    is preserved.
    """
    s = (t or "").strip().lower()
    # Hyphenated variants ('vac-crew') → space-separated.
    s = s.replace("-", " ")
    # Joined-word variants ('vaccrew') → space-separated. Word-boundary
    # guarded so unrelated tokens that happen to contain 'vaccrew' as a
    # substring are left untouched.
    s = re.sub(r"\bvaccrew\b", "vac crew", s)
    # Collapse any whitespace runs introduced by the substitutions above.
    s = re.sub(r"\s+", " ", s).strip()
    # Strip decorative trailing '?' / '#' with optional surrounding spaces.
    s = re.sub(r"\s*[\?#]+\s*$", "", s)
    return s


def _build_discovery_skip_index(
    client: Any, sheet_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Return a registry-version skip index for *sheet_ids* (D-11.1-01).

    Module-level (not a nested closure) so it is directly unit-testable,
    mirroring the Phase 10-03 ``sheet_registry`` resolvers. NEVER raises:
    the whole body is wrapped in an outer ``try``/``except Exception`` that
    degrades to an empty dict on ANY failure. This function must NEVER
    touch ``_failed_validation_sids`` -- a registry-read or version-probe
    failure is doubt, not a validation failure (Phase 11.1, D-11.1-01,
    RESEARCH Pitfall 3); doubt always falls through to
    ``_validate_single_sheet``'s existing, unchanged full-validation path.

    A sid is admitted to the returned index only when ALL of:
      - a ``sheet_registry`` watermark row exists for it;
      - the live Smartsheet version (from the ONE bulk probe below) is
        not None;
      - the watermark's ``last_sheet_version`` equals that live version;
      - the watermark's ``column_mapping`` is non-empty and contains
        ``Weekly Reference Logged Date`` (strict-mode parity with the
        full-validation path's own gate, see the return below);
      - the watermark's ``name`` is non-empty;
      - the watermark's ``mapping_schema`` marker equals the current
        ``MAPPING_SCHEMA_MARKER`` value (Phase 14 Plan 07, D-14-10) -- a
        null or stale marker means the stored ``column_mapping`` predates
        this marker (or an earlier synonym generation) and is not
        admissible from cache.
    Any other case is left OUT of the index -- "any doubt -> full
    validation" (D-11.1-01). The sixth condition above is additive and
    strictly ADDS a rejection: it can never admit a sid the first five
    conditions already excluded, and it never widens what counts as a
    match for any of them.

    Returns:
        dict[int, dict]: ``{sheet_id: {'id', 'name', 'column_mapping'}}``
        for every sid safe to skip full validation for this run.
    """
    try:
        watermarks = get_sheet_watermarks(sheet_ids)
        if not watermarks:
            # get_sheet_watermarks' own fail-open contract: empty means
            # "cannot confirm" (Supabase unavailable, or genuinely no
            # registry rows yet). Every sid falls through to full
            # validation below -- Phase 11.1, D-11.1-01.
            logging.info(
                "⏭️ Discovery skip index: no sheet_registry watermarks "
                "available -- all candidates will be fully validated "
                "(D-11.1-01)."
            )
            return {}

        # One-time bulk live-version probe, issued ONCE per
        # discover_source_sheets() call (not once per sheet). Kept in its
        # OWN try/except, deliberately separate from
        # _validate_single_sheet's existing except block below -- a probe
        # failure is doubt, never a validation failure (RESEARCH Pitfall 3).
        try:
            _list_result = smartsheet_call_with_retry(
                client.Sheets.list_sheets,
                include=['sheetVersion'],
                include_all=True,
                label="bulk sheet-version probe",
            )
        except Exception as e:
            logging.warning(
                f"⚠️ Bulk sheet-version probe failed (non-fatal, "
                f"D-11.1-01): {e} -- all candidates will be fully "
                f"validated."
            )
            return {}

        live_versions = {
            s.id: getattr(s, 'version', None)
            for s in (getattr(_list_result, 'data', None) or [])
        }

        candidate_ids = list(sheet_ids)
        if not any(
            live_versions.get(sid) is not None for sid in candidate_ids
        ):
            # RESEARCH Open Question 2 guard: the bulk probe returned no
            # usable version for ANY candidate -- degrade explicitly
            # rather than leaving operators to infer it sheet-by-sheet.
            logging.warning(
                "⚠️ Discovery skip index: bulk sheet-version probe "
                "returned no usable versions for any candidate sheet -- "
                "every sheet falls back to full validation (D-11.1-01)."
            )
            return {}

        index: dict[int, dict[str, Any]] = {}
        for sid in candidate_ids:
            watermark = watermarks.get(sid)
            if watermark is None:
                continue
            live_version = live_versions.get(sid)
            if live_version is None:
                continue
            if watermark.get('last_sheet_version') != live_version:
                continue
            mapping = watermark.get('column_mapping')
            if not mapping or 'Weekly Reference Logged Date' not in mapping:
                continue
            name = watermark.get('name')
            if not name:
                continue
            # Sixth condition (Phase 14 Plan 07, D-14-10-APPLIED): the
            # stored mapping-schema marker must equal the CURRENT
            # MAPPING_SCHEMA_MARKER value. A null marker means the
            # mapping was written before the marker existed (a
            # pre-Helper-#2 mapping, or any database that has not yet
            # received the plan 14-07 migration -- see
            # pipeline_memory/reader.py::get_sheet_watermarks' degrade,
            # which returns a null marker for every row in that case); a
            # stale marker means an earlier synonym generation. Either
            # case is NOT admitted from cache -- that sheet takes exactly
            # one full validation, after which the upsert writes the
            # current marker and it is admitted again on the next run.
            if watermark.get('mapping_schema') != MAPPING_SCHEMA_MARKER:
                continue
            index[sid] = {'id': sid, 'name': name, 'column_mapping': mapping}

        _sample = [(sid, live_versions.get(sid)) for sid in list(index)[:3]]
        logging.info(
            f"⏭️ Discovery skip index (D-11.1-01): {len(candidate_ids)} "
            f"candidate(s), {len(index)} eligible for registry-version "
            f"skip. Sample sid/version: {_sample}"
        )
        return index
    except Exception as e:
        # Outer safety net: this function must NEVER raise into
        # discover_source_sheets -- any unexpected failure degrades every
        # candidate to full validation (Phase 11.1, D-11.1-01).
        logging.warning(
            f"⚠️ Discovery skip index build failed unexpectedly "
            f"(non-fatal, D-11.1-01): {e}"
        )
        return {}


def discover_source_sheets(client):
    """Strict deterministic discovery: anchored keywords + type filtered. Skips sheets missing Weekly Reference Logged Date."""
    global _FOLDER_DISCOVERED_SUB_IDS, _FOLDER_DISCOVERED_ORIG_IDS, SUBCONTRACTOR_SHEET_IDS
    # Phase 09 W3 (D-01): bind the runtime-mutable discovery inputs from the
    # facade so test-time rebinds on generate_weekly_pdfs.NAME are honoured
    # (SUBCONTRACTOR_FOLDER_IDS / ORIGINAL_CONTRACT_FOLDER_IDS are test-poked
    # on the facade). The three set globals (SUBCONTRACTOR_SHEET_IDS /
    # _FOLDER_DISCOVERED_*) are this module's own live-proxy globals, rebound
    # above via the `global` statement.
    #
    # Phase 11 Plan 08 (INC-05, D-12): the on-disk discovery cache
    # (a local JSON file, its TTL and its incremental/fast-path branch)
    # is retired. Every run now validates
    # every candidate sheet (the previous "full discovery" branch,
    # unconditionally) — `FORCE_REDISCOVERY` is kept defined on the facade
    # for operator-runbook / backward-compat reasons but is a no-op here,
    # since there is no cache left to bypass. Cross-run sheet identity now
    # lives solely in `pipeline_memory.sheet_registry` (written via
    # `upsert_sheet_registry` and read via `get_sheet_watermarks`
    # immediately after this function returns in `pipeline/orchestrate.py`,
    # unchanged by this retirement) rather than in a discovery-local file.
    import generate_weekly_pdfs as _gwp  # noqa: PLC0415
    ORIGINAL_CONTRACT_FOLDER_IDS = _gwp.ORIGINAL_CONTRACT_FOLDER_IDS
    SUBCONTRACTOR_FOLDER_IDS = _gwp.SUBCONTRACTOR_FOLDER_IDS

    # ── ALWAYS run folder discovery FIRST (detects new sheets every run) ──────────
    # Folder listing is cheap (2-4 API calls + subfolder recursion).
    if SUBCONTRACTOR_FOLDER_IDS:
        _FOLDER_DISCOVERED_SUB_IDS = discover_folder_sheets(client, SUBCONTRACTOR_FOLDER_IDS, 'subcontractor')
        SUBCONTRACTOR_SHEET_IDS = SUBCONTRACTOR_SHEET_IDS | _FOLDER_DISCOVERED_SUB_IDS
        logging.info(f"📂 Subcontractor sheet IDs after folder merge: {len(SUBCONTRACTOR_SHEET_IDS)}")
    if ORIGINAL_CONTRACT_FOLDER_IDS:
        _FOLDER_DISCOVERED_ORIG_IDS = discover_folder_sheets(client, ORIGINAL_CONTRACT_FOLDER_IDS, 'original contract')

    base_sheet_ids = [
        3239244454645636, 2230129632694148, 1732945426468740, 4126460034895748,
        7899446718189444, 1964558450118532, 5905527830695812, 820644963897220,
        8002920231423876, 2308525217763204,  # Added per user request
        5892629871939460, 
        3756603854507908, # Added Intake Promax
        5833510251089796,  # Added per user request
        5291853336235908,  # Added per user request
        6399146438119300, # Added per user request
        2582148201533316, # Added Resiliency Promax Database 16
        589443900592004, # Added Resiliency Promax Database 17
        7112742503665540, # Added Resiliency Promax Database 18
        8882702989086596, #Added Resiliency Promax Database 19
        2329343909908356, #Added Resiliency Promax Database 20
        5635469074190212, #Added Resiliency Promax Database 21
        5962351384678276, #Added Resiliency Promax Database 22
        3892736567496580, #Added Resiliency Promax Database 23
        4973034927509380, #Added Resiliency Promax Database 24
        1705871626162052, # Added Resiliency Promax Database 25
        5214601672085380, #  Added Resiliency Promax Database 26
        8551186744430468, # Added Resiliency Promax Database 27
        7820299006332804, # Added Resiliency Promax Database 28
        1153867531112324, # Added Resiliency Promax Database 29
        6692045306417028, # Added Resiliency Promax Database 30
        249276132183940, # Added Intake Promax 2
        2126238714908548, # Added Promax Database 31
        366100316376964, # Added Promax Database 32
        1207776467439492, # Added Promax Database 33
        342733613911940, # Added Promax Database 34
        6658677403504516, # Added Promax Database 35
        7043847386255236, # Added Promax Database 36
        2920263713771396, # Added Intake Promax 3
        4317397608517508, # Added Resiliency Promax 37
        277473162907524, # Added Resiliency Promax (New)
        1697214691757956, # Added Resiliency Promax 38
        8823469929090948, # Added Resiliency Promax 39
        692599695298436, #Added Resiliency Promax 40
        2183127494512516, #Added Resiliency Promax 42
        4774094567329668, #Added Resiliency Promax 41
        5067039388422020, #Adde Resiliency Promax 44
        888996134604676, #Added Resiliency Promax 43
        6920127724343172, #Added Resiliency Promax 45
        6587491768291204, #Added Intake Promax 4
        1804369797271428, #Added Resiliency Promax Database 46
        2873734244290436, #Added Resiliency Promax Database 47
        8153606260739972, #Added Resiliency Promax Database 48
        7630927397080964, #Added Resiliency Promax Database 49
        4017481216642948, #Added Resiliency Promax Database 50
        1326553209196420, #Added Resiliency Promax Database 51
        6479287751233412, #Added Resiliency Promax Database 52
        2672627970690948, #Added Resiliency Promax Database 53
        3800355386118020, #Added Intake Promax Database 5
        6123743714692996, #Added Resiliency Promax Database 54
        3804822152105860, #Added Resiliency Promax Database 55
        5065263654326148, #Added Resiliency Promax Database 56
        5417244814167940, #Added Resiliency Promax Database 57
        2431001297899396, #Added Resiliency Promax Database 58
        4085014678425476, #Added Intake Promax 6
        1080481698238340, #Added Resiliency Promax Database 59
        8391967734976388, #Added Resiliency Promax Database 60
        2233624515530628, #Added Resiliency Promax Database 61
        2780425391918980 #Added Resiliency Promax Database 62
        
        

    ]

    # OPTIONAL SPEED-UP FOR TESTING: allow overriding sheet list via env LIMITED_SHEET_IDS
    # Comma-separated list of numeric sheet IDs. If provided, we restrict discovery to only these.
    _limited_ids_raw = os.getenv('LIMITED_SHEET_IDS')
    if _limited_ids_raw:
        try:
            limited_ids = [int(x.strip()) for x in _limited_ids_raw.split(',') if x.strip()]
            if limited_ids:
                logging.info(f"⏩ LIMITED_SHEET_IDS override active ({len(limited_ids)} IDs); restricting discovery to provided list")
                base_sheet_ids = limited_ids
        except Exception as e:
            logging.warning(f"⚠️ LIMITED_SHEET_IDS parse failed '{_limited_ids_raw}': {e}")
    
    # Merge folder-discovered sheet IDs (populated unconditionally at top of function)
    _folder_ids = _FOLDER_DISCOVERED_SUB_IDS | _FOLDER_DISCOVERED_ORIG_IDS
    if _folder_ids:
        existing = set(base_sheet_ids)
        new_ids = _folder_ids - existing
        if new_ids:
            base_sheet_ids.extend(sorted(new_ids))
            logging.info(f"📂 Merged {len(new_ids)} folder-discovered sheet(s) into discovery list (total: {len(base_sheet_ids)})")
        else:
            logging.info(f"📂 All {len(_folder_ids)} folder-discovered sheet(s) already in base list")

    # Phase 11.1 (D-11.1-01): registry-version skip index, computed ONCE
    # before the executor loop starts (not per sheet). Read by
    # _validate_single_sheet's fast path below via closure -- same
    # capture pattern the closure already uses for `client` and
    # `_failed_validation_sids`.
    _discovery_skip_index = _build_discovery_skip_index(client, base_sheet_ids)
    _discovery_skip_sids: list[int] = []
    _set_last_discovery_skip_sids([])

    discovered = []

    def _validate_single_sheet(sid):
        """Validate a single sheet and return its discovery dict (or None if invalid)."""
        # Phase 11.1 (D-11.1-01): registry-version skip fast path. Pure,
        # side-effect-free short-circuit -- placed ABOVE the try: below so
        # a skip-index miss can never land inside the except Exception
        # block that feeds _failed_validation_sids. A hit returns the
        # identical {'id','name','column_mapping'} contract the full path
        # returns at the bottom of this function, from already-verified
        # registry data; a miss falls straight through, untouched.
        _skip_hit = _discovery_skip_index.get(sid)
        if _skip_hit is not None:
            _discovery_skip_sids.append(sid)
            return {
                'id': _skip_hit['id'],
                'name': _skip_hit['name'],
                # Copy the nested mapping so a downstream mutation of the
                # returned dict cannot corrupt the shared skip index.
                'column_mapping': dict(_skip_hit['column_mapping']),
            }
        try:
            # PERFORMANCE FIX (Phase 11.1, G-11.1-4): bound the validation
            # read to the first three rows -- only sheet.columns and
            # sheet.name are consumed below, and those same three rows
            # double as the date-column sample set (see the cache seed a
            # few lines down). The previous optional-elements keyword this
            # call carried never bounded rows at all, so every miss of the
            # D-11.1-01 registry skip paid a full-row download of every
            # source sheet: 26-41 s/sheet at 8 workers, 3,214-4,999 s for
            # 121 sheets on runs 33634833356 / 33647771644. Bounding the
            # read also lowers the Error 4000 exposure on large sheets
            # during discovery rather than re-introducing it.
            # RESILIENCE FIX: retry transient API errors (residual 4000, server
            # timeout, network drop) so a single blip does not silently drop a
            # whole source sheet (and its billing rows). Bounded backoff.
            _paged_validation = False
            try:
                sheet = smartsheet_call_with_retry(
                    client.Sheets.get_sheet, sid,
                    row_numbers=list(range(1, 4)),
                    label=f"validate sheet {sid}",
                )
            except Exception as _limit_exc:
                # 2026-12 outage: a sheet over Smartsheet's cell limit
                # answers this unpaged read with API 5732, which made
                # the fail-closed guard below abort every run. The same
                # three rows are still served by a PAGED read, so use
                # that instead of dropping the sheet. Any other error
                # takes the unchanged failure path.
                if not is_cell_limit_error(_limit_exc):
                    raise
                sheet = smartsheet_call_with_retry(
                    client.Sheets.get_sheet, sid, page_size=3, page=1,
                    label=f"validate sheet {sid} (paged, over cell limit)",
                )
                _paged_validation = True
                sentry_capture_sheet_over_cell_limit(sid, "discovery")
            _warn_sheet_cell_capacity(
                sid, sheet, paged=_paged_validation)
            cols = sheet.columns
            mapping = {}
            by_title = { _title(c.title): c for c in cols }
            # Exact matches
            w_exact = by_title.get(_title('Weekly Reference Logged Date'))
            s_exact = by_title.get(_title('Snapshot Date'))
            if w_exact: mapping['Weekly Reference Logged Date'] = w_exact.id
            if s_exact: mapping['Snapshot Date'] = s_exact.id
            # Date candidates
            date_candidates = [c for c in cols if str(c.type).upper() in ('DATE','DATETIME')]
            if 'Weekly Reference Logged Date' not in mapping:
                keyed = [c for c in date_candidates if 'date' in _title(c.title) and any(k in _title(c.title) for k in ('weekly','reference','logged','week ending'))]
                if keyed:
                    mapping['Weekly Reference Logged Date'] = keyed[0].id
            if 'Snapshot Date' not in mapping:
                keyed = [c for c in date_candidates if 'date' in _title(c.title) and 'snapshot' in _title(c.title)]
                if keyed:
                    mapping['Snapshot Date'] = keyed[0].id
            # Sample fallback — fetch sample rows ONCE for all column checks
            # Phase 11.1 (G-11.1-4): seed the cache from the row-bounded
            # validation fetch above instead of leaving it unset -- that
            # response already carries up to three rows, so this reuses
            # them instead of paying a second get_sheet round trip. A valid
            # EMPTY rows list (an empty source sheet) is still a seeded
            # sample set -- keep it as [] so the diagnostics below do not
            # repeat the bounded fetch (PR #384 review). `None` stays the
            # "not seeded" sentinel ONLY for the rare response that carries
            # no rows attribute at all, which still falls through to the
            # lazy fetch below unchanged.
            _rows_attr = getattr(sheet, 'rows', None)
            _sample_rows_cache = (
                list(_rows_attr) if _rows_attr is not None else None
            )
            def _get_sample_rows():
                nonlocal _sample_rows_cache
                if _sample_rows_cache is None:
                    try:
                        _sample_sheet = client.Sheets.get_sheet(sid, row_numbers=list(range(1, 4)))
                        _sample_rows_cache = _sample_sheet.rows if _sample_sheet.rows else []
                    except Exception:
                        _sample_rows_cache = []
                return _sample_rows_cache

            def _extract_col_samples(col_id):
                """Extract sample values for a column from the cached sample rows."""
                vals = []
                for row in _get_sample_rows():
                    for cell in row.cells:
                        if cell.column_id == col_id:
                            val = getattr(cell, 'value', None)
                            if val is None:
                                val = getattr(cell, 'display_value', None)
                            if val is not None:
                                vals.append(str(val))
                            break
                return vals

            if 'Weekly Reference Logged Date' not in mapping:
                for c in date_candidates:
                    t = _title(c.title)
                    if 'date' in t and any(k in t for k in ('weekly','reference','logged','week ending')):
                        samples = _extract_col_samples(c.id)
                        if any(re.match(r'^\d{4}-\d{2}-\d{2}', v) for v in samples):
                            mapping['Weekly Reference Logged Date'] = c.id
                            break
            if 'Snapshot Date' not in mapping:
                for c in date_candidates:
                    t = _title(c.title)
                    if 'date' in t and 'snapshot' in t:
                        samples = _extract_col_samples(c.id)
                        if any(re.match(r'^\d{4}-\d{2}-\d{2}', v) for v in samples):
                            mapping['Snapshot Date'] = c.id
                            break
            # Non-date synonyms
            synonyms = {
                'Foreman':'Foreman','Work Request #':'Work Request #','Dept #':'Dept #','Customer Name':'Customer Name','Work Order #':'Work Order #','Area':'Area',
                'Pole #':'Pole #','Point #':'Pole #','Point Number':'Pole #','CU':'CU','Billable Unit Code':'CU','Work Type':'Work Type','CU Description':'CU Description',
                'Unit Description':'CU Description','Unit of Measure':'Unit of Measure','UOM':'Unit of Measure','Quantity':'Quantity','Qty':'Quantity','# Units':'Quantity',
                'Units Total Price':'Units Total Price','Total Price':'Units Total Price','Redlined Total Price':'Units Total Price','Scope #':'Scope #','Scope ID':'Scope #',
                'Job #':'Job #','Units Completed?':'Units Completed?','Units Completed':'Units Completed?',
                # Helper variant columns (exact names with brackets as authoritative)
                'Helper Job [#]':'Helper Job #',  # Exact spelling with brackets
                'Helper Job':'Helper Job #',      # Fallback synonym
                'Helper Job #':'Helper Job #',    # Ensure direct exact match is captured
                'Helper Dept #':'Helper Dept #',
                'Foreman Helping?':'Foreman Helping?',
                'Helping Foreman Completed Unit?':'Helping Foreman Completed Unit?',
                # VAC Crew variant columns (row-level detection — mirrors helper pattern)
                'VAC Crew Helping?':'VAC Crew Helping?',
                'Vac Crew Helping?':'VAC Crew Helping?',          # Case variant
                'Vac Crew Completed Unit?':'Vac Crew Completed Unit?',
                'VAC Crew Completed Unit?':'Vac Crew Completed Unit?',  # Case variant
                'VAC Crew Dept #':'VAC Crew Dept #',
                'Vac Crew Dept #':'VAC Crew Dept #',              # Case variant
                'Vac Crew Job #':'Vac Crew Job #',
                'VAC Crew Job #':'Vac Crew Job #',                # Case variant
                'Vac Crew Email Address':'Vac Crew Email Address',
                'VAC Crew Email Address':'Vac Crew Email Address', # Case variant
                # Helper #2 variant columns (Phase 14, D-14-10 — the second
                # independently identifiable helping-foreman slot; row-level
                # detection mirrors the Helper #1 pattern above). Bracket
                # form maps to the canonical title, mirroring 'Helper Job [#]'.
                'Foreman Helping? #2':'Foreman Helping? #2',
                'Foreman Helper #2 Active?':'Foreman Helper #2 Active?',
                'Helping Foreman #2 Completed Unit?':'Helping Foreman #2 Completed Unit?',
                'Helper #2 Dept #':'Helper #2 Dept #',
                'Helper #2 Job [#]':'Helper #2 Job #',   # bracket form -> canonical
                'Foreman Helper #2 Email':'Foreman Helper #2 Email',
            }
            # Phase 15 (D-15-08): Foreman Notes column, exact title, only
            # when the effective scope is not off.
            if _fn.mapping_enabled():
                synonyms[_fn.NOTES_KEY] = _fn.NOTES_KEY
            # COLUMN MAPPING DEBUG: Log all column titles to verify helper and VAC Crew columns
            helper_columns_found = []
            vac_crew_columns_found = []
            for c in cols:
                # Check for helper-related columns specifically
                if 'Helper' in c.title or 'Helping' in c.title:
                    helper_columns_found.append(c.title)
                # Check for VAC Crew-related columns (case-insensitive so lowercase
                # or hyphenated variants like 'vac crew' / 'vac-crew' still surface
                # in logs and feed the fuzzy fallback pass below).
                _ct_lower = (c.title or '').lower()
                if 'vac crew' in _ct_lower or 'vaccrew' in _ct_lower or 'vac-crew' in _ct_lower:
                    vac_crew_columns_found.append(c.title)

                if c.title in synonyms and synonyms[c.title] not in mapping:
                    mapping[synonyms[c.title]] = c.id
                    # Log helper column mappings specifically
                    if 'Helper' in c.title:
                        logging.info(f"🔧 MAPPED HELPER COLUMN: '{c.title}' -> '{synonyms[c.title]}' (column ID: {c.id})")
                    # Log VAC Crew column mappings
                    if 'Vac Crew' in c.title or 'VAC Crew' in c.title:
                        logging.info(f"🚐 MAPPED VAC CREW COLUMN: '{c.title}' -> '{synonyms[c.title]}' (column ID: {c.id})")

            # ── VAC Crew column fuzzy fallback ──
            # The exact-match pass above only catches the two literal case variants
            # declared in `synonyms` (e.g. 'VAC Crew Helping?' and 'Vac Crew Helping?').
            # Operators occasionally introduce subtle variants on a new sheet —
            # trailing / leading whitespace, missing or extra '?', double internal
            # spaces, all-caps 'VAC CREW', all-lowercase 'vac crew' — and any such
            # variant silently fails to map. When the two KEY columns
            # ('VAC Crew Helping?' and 'Vac Crew Completed Unit?') aren't in
            # `mapping`, `sheet_has_vac_crew_columns` in _fetch_and_process_sheet
            # evaluates False and the row-level VAC Crew detection block is
            # skipped wholesale — the sheet produces zero _VacCrew Excel files
            # regardless of row content. This fallback runs ONLY when a canonical
            # VAC Crew key is missing, so helper/primary mappings are unaffected
            # and existing exact-match behaviour is preserved.
            _vac_crew_fuzzy_canonicals = [
                'VAC Crew Helping?',
                'Vac Crew Completed Unit?',
                'VAC Crew Dept #',
                'Vac Crew Job #',
                'Vac Crew Email Address',
            ]
            _already_mapped_ids = set(mapping.values())
            for _canonical in _vac_crew_fuzzy_canonicals:
                if _canonical in mapping:
                    continue
                _target_norm = _normalize_column_title_for_vac_crew(_canonical)
                for c in cols:
                    if c.id in _already_mapped_ids:
                        continue
                    if _normalize_column_title_for_vac_crew(c.title) == _target_norm:
                        mapping[_canonical] = c.id
                        _already_mapped_ids.add(c.id)
                        logging.warning(
                            f"🚐 VAC Crew column FUZZY-MATCHED on sheet ID {sid}: "
                            f"'{c.title}' -> '{_canonical}'. Consider adding '{c.title}' "
                            f"as an explicit synonym if this variant is permanent."
                        )
                        break

            # Log summary of helper columns found
            if helper_columns_found:
                logging.info(f"🔧 All helper/helping columns found in sheet: {helper_columns_found}")
            # Log summary of VAC Crew columns found
            if vac_crew_columns_found:
                logging.info(f"🚐 VAC Crew columns found in sheet: {vac_crew_columns_found}")

            # Actionable WARNING: VAC Crew-looking columns exist but the two key
            # mappings still didn't resolve after the fuzzy pass — detection will
            # be DISABLED for this sheet until the column titles are aligned with
            # `_vac_crew_fuzzy_canonicals`. Surface the raw titles so operators
            # can see exactly which variant is on the sheet.
            if vac_crew_columns_found and not (
                'VAC Crew Helping?' in mapping
                and 'Vac Crew Completed Unit?' in mapping
            ):
                logging.warning(
                    f"🚐⚠️ VAC Crew columns visible on sheet ID {sid} but key "
                    f"mappings incomplete after fuzzy pass: "
                    f"titles_seen={vac_crew_columns_found}, "
                    f"mapped_vac_crew_keys={[k for k in _vac_crew_fuzzy_canonicals if k in mapping]}. "
                    f"VAC Crew row detection will be DISABLED for this sheet until "
                    f"titles match a canonical form in _vac_crew_fuzzy_canonicals."
                )


            if 'Weekly Reference Logged Date' in mapping:
                w_id = mapping['Weekly Reference Logged Date']
                s_id = mapping.get('Snapshot Date')
                w_samples = _extract_col_samples(w_id)
                s_samples = _extract_col_samples(s_id) if s_id else []
                logging.info(f"Sheet {sheet.name} (ID {sid}) date columns:")
                logging.info(f"  Weekly Reference Logged Date (ID {w_id}) samples: {w_samples}")
                if s_id:
                    logging.info(f"  Snapshot Date (ID {s_id}) samples: {s_samples}")
                logging.info(f"✅ Added sheet: {sheet.name} (ID: {sid})")
                return {'id': sid,'name': sheet.name,'column_mapping': mapping}
            else:
                logging.warning(f"❌ Skipping sheet {sheet.name} (ID {sid}) - Weekly Reference Logged Date not found (strict mode)")
                return None
        except Exception as e:
            # Loud failure: a dropped source sheet = missing billing rows.
            # Transient errors were already retried (get_sheet above is wrapped
            # in smartsheet_call_with_retry), so a failure here is persistent.
            # Escalate to a SANITIZED Sentry capture (frame locals stripped) so
            # the drop is loud WITHOUT exfiltrating sampled row PII held in this
            # frame's locals (_sample_rows_cache etc.) — a raw capture_exception
            # would ship those because the SDK runs include_local_variables=True.
            # PR #373 review (fail-closed): also record the failure so the
            # run ABORTS after the loop instead of continuing with an
            # incomplete set of billing rows — distinct from the strict-mode
            # column skip above, which is a legitimate disqualification.
            logging.warning(f"⚡ Failed to validate sheet {sid}: {e}")
            # Only a failure that survives the second try below is a
            # dropped sheet worth a Sentry event.
            if _final_validation_try:
                sentry_capture_sheet_drop(sid, e)
            _failed_validation_sids.append(sid)
            return None

    # Phase 11 Plan 08 (INC-05, D-12): always validate every candidate sheet
    # from scratch — this was previously the "full discovery" branch, now
    # the only branch. Cross-run sheet identity (name, column_mapping) now
    # persists solely in `pipeline_memory.sheet_registry`, written by
    # `pipeline/orchestrate.py`'s `upsert_sheet_registry` call immediately
    # after this function returns.
    # Validation-exception collector (PR #373 review): appended by
    # _validate_single_sheet's except branch, list.append is atomic under
    # the GIL so the parallel workers need no lock.
    _failed_validation_sids: list = []
    # Read by _validate_single_sheet's except branch (closure); True only
    # during the second try below.
    _final_validation_try = False
    logging.info(f"🚀 Starting parallel discovery with {PARALLEL_WORKERS_DISCOVERY} workers for {len(base_sheet_ids)} sheets...")
    _discovery_start = datetime.datetime.now()
    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS_DISCOVERY) as executor:
        futures = {executor.submit(_validate_single_sheet, sid): sid for sid in base_sheet_ids}
        for i, future in enumerate(as_completed(futures), 1):
            sid = futures[future]
            result = future.result()
            if result is not None:
                discovered.append(result)
                logging.info(f"   ✅ [{i}/{len(futures)}] Discovered: {result['name']} (ID: {sid})")
            else:
                logging.info(f"   ❌ [{i}/{len(futures)}] Skipped sheet ID {sid}")
    if _failed_validation_sids:
        # Second try, once every other sheet is validated. A sheet that
        # fails again still aborts the run below (INC-05); no Smartsheet
        # call is added when every sheet validated.
        _retry_sids = list(_failed_validation_sids)
        _failed_validation_sids.clear()
        _final_validation_try = True
        logging.warning(
            f"🔁 {len(_retry_sids)} sheet(s) failed validation; trying "
            "them once more before continuing..."
        )
        with ThreadPoolExecutor(
            max_workers=PARALLEL_WORKERS_DISCOVERY
        ) as executor:
            for result in executor.map(_validate_single_sheet, _retry_sids):
                if result is not None:
                    discovered.append(result)
                    logging.info(
                        f"   ✅ Second try discovered: {result['name']} "
                        f"(ID: {result['id']})"
                    )
    _discovery_elapsed = (datetime.datetime.now() - _discovery_start).total_seconds()
    logging.info(f"⚡ Discovery complete: {len(discovered)} sheets validated in {_discovery_elapsed:.1f}s (parallel w/{PARALLEL_WORKERS_DISCOVERY} workers)")
    # Phase 11.1 (D-11.1-01): operator-visible validation split. Additive
    # — the line above is unchanged so any source-pin over its text stays
    # intact. Identifiers and counts only, no row/column values.
    _candidate_count = len(base_sheet_ids)
    _skipped_count = len(_discovery_skip_sids)
    _full_count = _candidate_count - _skipped_count
    logging.info(
        f"⏭️ Discovery validation split: {_candidate_count} candidates, "
        f"{_skipped_count} skipped via sheet_registry, {_full_count} "
        f"fully validated (D-11.1-01)"
    )
    # Phase 14 Plan 13 (O-14-E): publish the admitted ids for the
    # sheet_registry marker decision in pipeline/orchestrate.py.
    _set_last_discovery_skip_sids(_discovery_skip_sids)
    if _failed_validation_sids:
        # PR #373 review (fail-closed). Before INC-05, the 7-day discovery
        # cache masked a validation failure on most runs; now every run
        # validates every sheet, so continuing past a persistent failure
        # would silently process an incomplete row set and upload REDUCED
        # billing files for every group the missing sheet feeds. A failed
        # run is recoverable (next cron, operator alerted via Sentry);
        # silently short billing output is not. Strict-mode column skips
        # (the `return None` branch above) are legitimate
        # disqualifications and do not trip this guard.
        raise RuntimeError(
            "Source-sheet validation failed for "
            f"{len(_failed_validation_sids)} sheet(s) after retries: "
            f"{sorted(_failed_validation_sids)} — aborting instead of "
            "continuing with incomplete billing input (INC-05 "
            "fail-closed guard)."
        )
    return discovered
