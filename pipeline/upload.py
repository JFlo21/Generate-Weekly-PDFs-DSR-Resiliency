"""pipeline.upload -- Smartsheet target-sheet mapping + upload-task building (W5).

BILLING GUARD: the delete-old-then-upload attachment replacement order and the
Sentry-instrumented ``attach_file_to_row`` boundary live in the facade's upload
worker; this module owns the target-sheet WR# map builders (with collision
quarantine, D-22 / Living Ledger rounds 6/7/9) and the per-group upload-task
builder (dual-routing to TARGET_SHEET_ID + SUBCONTRACTOR_PPP_SHEET_ID, D-12 /
SUB-03). PARALLEL_WORKERS <= 8 (Smartsheet 300 req/min) is unchanged; the
ThreadPoolExecutor upload worker itself stays in the facade.

``create_target_sheet_map`` / ``_build_upload_tasks_for_group`` bind the
test-mutable / facade-resident sheet-id constants (TARGET_SHEET_ID,
SUBCONTRACTOR_PPP_SHEET_ID) from the generate_weekly_pdfs facade at entry so
test-time rebinds on generate_weekly_pdfs.NAME are honoured (production value is
identical -- the facade re-exports pipeline.config; SUBCONTRACTOR_PPP_SHEET_ID
is facade-resident). ``create_target_sheet_map_for`` reads no facade-resident
constants and is relocated fully byte-for-byte.

Symbols relocated byte-for-byte from ``generate_weekly_pdfs.py`` (W5):
  create_target_sheet_map_for, create_target_sheet_map,
  _build_upload_tasks_for_group

Also the PURE upload time-reserve / deadline arithmetic (2026-12-21) that
keeps TIME_BUDGET_MINUTES covering generation + uploads + hash flush:
reserve_file_count, upload_reserve_minutes,
generation_budget_stop_reason, upload_deadline
(budget minus a HASH_SAVE_SECONDS_PER_FILE allowance per queued file and
a publish allowance -- PUBLISH_SECONDS_PER_FILE per workbook beyond the
PUBLISH_CUSHION_CREDIT_MINUTES credit -- for the post-Python publish
step), upload_deadline_passed.
"""
from __future__ import annotations

import datetime
import json
import logging
from types import SimpleNamespace
from typing import Any, Iterable

import sentry_sdk

from pipeline.config import _RE_SANITIZE_HELPER_NAME
from pipeline.observability import _redact_exception_message
from pipeline.retry import (
    MalformedResponseError,
    json_error_http_status,
    smartsheet_call_with_retry,
)

logger = logging.getLogger(__name__)


def _build_target_sheet_map(client, sheet_id):
    """Build a sanitized ``{wr_num: target_row}`` map for any target
    sheet id.

    Phase 01 Plan 04 Task 1: extracted from the legacy
    ``create_target_sheet_map(client)`` so the dual-routing pipeline
    can build a SECOND target_map against ``SUBCONTRACTOR_PPP_SHEET_ID``
    for ``_ReducedSub`` / ``_ReducedSub_Helper_<name>`` uploads (D-12,
    SUB-03) while keeping the original TARGET_SHEET_ID map for every
    other variant.

    Critical invariants (D-22 / Living Ledger rounds 6, 7, 9):

    - Producer-side sanitization via ``_RE_SANITIZE_HELPER_NAME``
      applied at populate time — so consumer-side
      ``target_map[sanitized_wr]`` lookups in the main loop hit
      consistently across both target_maps (round-7 /
      2026-04-23 18:25).
    - Collision quarantine state (``_quarantined_keys`` /
      ``_seen_raw_for_key``) is FUNCTION-LOCAL: declared inside this
      helper's body, NOT at module scope (Plan 4 Warning 5). Each
      call owns its own quarantine sets so a duplicate WR# on one
      target sheet cannot poison the lookup table for another.
    - On collision, BOTH ambiguous raw values are removed from
      ``target_map`` and the sanitized key is quarantined (round-6
      P1). Loud not-found is strictly safer than silent wrong-row
      upload.

    Returns:
        Tuple of ``(target_map dict, target_sheet object)``. Mirrors
        the legacy return shape so the back-compat wrapper
        ``create_target_sheet_map(client)`` is a drop-in.
    """
    try:
        with sentry_sdk.start_span(op="smartsheet.api", name="Fetch target sheet for WR mapping") as span:
            # A failed read here empties the map, and an empty map means
            # no upload to this sheet for the whole run.
            target_sheet = smartsheet_call_with_retry(
                client.Sheets.get_sheet,
                sheet_id,
                label=f"target sheet {sheet_id} WR map",
            )
            span.set_data("target_sheet_id", sheet_id)
            span.set_data("row_count", len(target_sheet.rows) if target_sheet.rows else 0)
        target_map: dict = {}

        # Find the Work Request # column
        wr_column_id = None
        for column in target_sheet.columns:
            if column.title == 'Work Request #':
                wr_column_id = column.id
                break

        if not wr_column_id:
            logging.error(
                f"Work Request # column not found in target sheet "
                f"{sheet_id}"
            )
            return {}, None, frozenset()

        # Map work request numbers to rows. Sanitize with the same
        # filesystem-safety regex used on source-row WR#s so downstream
        # ``target_map.get(sanitized_wr)`` lookups are consistent. For
        # realistic numeric WR#s this is a no-op; for any row with a
        # path-traversal-bearing WR the sanitized key matches the same
        # key the generation pipeline uses, so skip checks, upload
        # tasks, and attachment deletion all agree.
        #
        # Codex P2 guardrail: sanitize+truncate can (in principle)
        # collapse two distinct WR# cell values to the same key — e.g.
        # values that differ only in stripped characters, or IDs whose
        # first 50 chars happen to match. A silent overwrite would
        # retarget uploads / attachment deletes to the wrong row.
        # Track which raw value first produced a given sanitized key;
        # on collision, log a WARNING, quarantine the sanitized key,
        # and remove any existing mapping so both (or all) ambiguous
        # WRs are skipped deterministically until the target sheet is
        # deduplicated. A loud "not found in target sheet" warning
        # is strictly safer than a silent wrong-row upload.
        #
        # FUNCTION-LOCAL per Plan 04 Task 1 Warning 5: each invocation
        # owns its own quarantine sets so two target_map builds (one
        # for TARGET_SHEET_ID, one for SUBCONTRACTOR_PPP_SHEET_ID)
        # cannot poison each other. A module-level set would let a
        # duplicate WR# on one sheet remove the same WR# from the
        # other sheet's map — silently breaking dual-routing.
        _seen_raw_for_key: dict = {}
        _quarantined_keys: set = set()
        _collisions = 0
        for row in target_sheet.rows:
            for cell in row.cells:
                if cell.column_id == wr_column_id and cell.display_value:
                    raw_wr = str(cell.display_value).split('.')[0]
                    wr_num = _RE_SANITIZE_HELPER_NAME.sub('_', raw_wr)[:50]
                    if wr_num in _quarantined_keys:
                        # Already ambiguous — don't re-add under any
                        # raw value. Log once per collision instance
                        # so operators see every colliding row.
                        _collisions += 1
                        prior_raw = _seen_raw_for_key.get(
                            wr_num, '<quarantined>',
                        )
                        logging.warning(
                            f"⚠️ Target-sheet WR# collision (already quarantined): "
                            f"raw={raw_wr!r} also maps to sanitized key "
                            f"{wr_num!r} (prior seen: {prior_raw!r}) on sheet "
                            f"{sheet_id}. Uploads for this WR will be skipped "
                            f"until the target sheet is deduplicated."
                        )
                    elif wr_num in target_map:
                        prior_raw = _seen_raw_for_key.get(wr_num, '<unknown>')
                        if prior_raw != raw_wr:
                            # Collision: quarantine the key to prevent
                            # uploads from silently targeting the wrong
                            # row. The upload site's
                            # ``if wr_num in target_map`` check will
                            # then correctly return False for BOTH
                            # WRs, and the existing "not found in
                            # target sheet" warning fires so operators
                            # know to audit the target sheet. Removing
                            # both is strictly safer than keeping one
                            # — a silent wrong-row upload corrupts
                            # Smartsheet attachments; a loud
                            # not-found failure prompts cleanup.
                            _collisions += 1
                            del target_map[wr_num]
                            _quarantined_keys.add(wr_num)
                            logging.warning(
                                f"⚠️ Target-sheet WR# collision after sanitization "
                                f"on sheet {sheet_id}: raw={raw_wr!r} and prior "
                                f"raw={prior_raw!r} both map to sanitized key "
                                f"{wr_num!r}; QUARANTINING the key from "
                                f"target_map. Uploads for both WRs will be "
                                f"skipped until the target sheet is "
                                f"deduplicated — a 'not found in target "
                                f"sheet' warning will follow for each."
                            )
                    else:
                        target_map[wr_num] = row
                        _seen_raw_for_key[wr_num] = raw_wr
                    break

        if _collisions:
            logging.warning(
                f"⚠️ Target sheet {sheet_id} map had {_collisions} "
                f"sanitized-WR# collision event(s) across "
                f"{len(_quarantined_keys)} quarantined key(s) — "
                f"affected uploads will be skipped with 'not found in "
                f"target sheet' warnings."
            )
        logging.info(
            f"Created target sheet map for {sheet_id} with "
            f"{len(target_map)} work requests"
        )
        return target_map, target_sheet, frozenset(_quarantined_keys)

    except Exception as e:
        logging.error(
            f"Failed to create target sheet map for {sheet_id}: "
            f"{_redact_exception_message(e)}"
        )
        return {}, None, frozenset()


def create_target_sheet_map_with_quarantine(client, sheet_id):
    """``(target_map, target_sheet, quarantined_keys)`` for *sheet_id*.

    *quarantined_keys* is the frozenset of sanitized WR keys the builder
    REMOVED from ``target_map`` because two target rows collided on
    them (PR #365 / Greptile): those WRs DO have target rows, so a
    caller classifying "absent from the map" must treat them as a
    target-sheet duplicate, never as a missing source row.
    """
    return _build_target_sheet_map(client, sheet_id)


def create_target_sheet_map_for(client, sheet_id):
    """Back-compat two-tuple ``(target_map, target_sheet)`` view of
    ``create_target_sheet_map_with_quarantine`` (all pre-existing
    callers and tests)."""
    target_map, target_sheet, _quarantined = _build_target_sheet_map(
        client, sheet_id,
    )
    return target_map, target_sheet


def create_target_sheet_map(client):
    """Back-compat wrapper around ``create_target_sheet_map_for``.

    Preserved so existing call sites and tests continue to operate
    against the primary ``TARGET_SHEET_ID`` without churn. New code
    that needs a different sheet should call
    ``create_target_sheet_map_for(client, sheet_id)`` directly.

    Returns:
        Tuple of (target_map dict, target_sheet object) for reuse in cleanup.
    """
    # Phase 09 W5 (behaviour-preserving relocation): bind the
    # test-mutable / facade-resident sheet-id constant from the
    # generate_weekly_pdfs facade so test-time rebinds on
    # generate_weekly_pdfs.NAME are honoured (production value is
    # identical -- the facade re-exports pipeline.config).
    import generate_weekly_pdfs as _gwp  # noqa: PLC0415
    TARGET_SHEET_ID = _gwp.TARGET_SHEET_ID
    return create_target_sheet_map_for(client, TARGET_SHEET_ID)


def _build_upload_tasks_for_group(
    *,
    variant,
    wr_num,
    target_map,
    target_map_ppp,
    excel_path,
    filename,
    identifier,
    file_identifier,
    data_hash,
    week_raw,
    group_key,
):
    """Build the list of upload-task dicts for a single generated
    Excel file.

    Phase 01 Plan 04 Task 2: routes ``reduced_sub`` /
    ``reduced_sub_helper`` to BOTH ``TARGET_SHEET_ID`` and
    ``SUBCONTRACTOR_PPP_SHEET_ID`` (D-12 / SUB-03); every other
    variant routes to ``TARGET_SHEET_ID`` only. Each task carries
    its own ``target_sheet_id`` so the ``_upload_one`` worker
    resolves uploads to the correct sheet without consulting a
    global.

    Sanitization parity (Warning 9): the same ``wr_num`` value is
    reused for both ``target_map[wr_num]`` and
    ``target_map_ppp[wr_num]`` lookups. Because
    ``_RE_SANITIZE_HELPER_NAME`` is idempotent and both maps are
    populated using it at producer-side (see
    ``create_target_sheet_map_for``), this single sanitisation upstream
    is sufficient — no re-sanitisation is needed at the consumer.

    Independent quarantine (Warning 5 / round-6): the two target_maps
    own their own quarantine sets. If a WR# is quarantined on one
    sheet, the lookup returns False there but may still succeed on
    the other sheet — producing exactly the upload behaviour
    operators expect (uploads only to sheets whose WR# is
    unambiguous, with operator-visible WARNINGs on the quarantined
    side).

    Args:
        variant: One of ``primary`` / ``helper`` / ``vac_crew`` /
            ``aep_billable`` / ``aep_billable_helper`` /
            ``reduced_sub`` / ``reduced_sub_helper`` / ``helper2`` /
            ``aep_billable_helper2`` / ``reduced_sub_helper2``.
        wr_num: Sanitised WR# (already passed through
            ``_RE_SANITIZE_HELPER_NAME`` at the main-loop derivation
            site).
        target_map: Primary ``TARGET_SHEET_ID`` mapping
            (``{sanitized_wr: row}``).
        target_map_ppp: Secondary ``SUBCONTRACTOR_PPP_SHEET_ID``
            mapping; empty / unreachable → reduced-sub routing
            degrades to single-target with a WARNING.
        excel_path / filename / identifier / file_identifier /
            data_hash / week_raw / group_key: Pass-through payload
            consumed by ``_upload_one``.

    Returns:
        A list of upload-task dicts. ``[]`` if ``wr_num`` is blank
        or neither map carries the WR.
    """
    # Phase 09 W5 (behaviour-preserving relocation): bind the
    # test-mutable / facade-resident sheet-id constants from the
    # generate_weekly_pdfs facade so test-time rebinds on
    # generate_weekly_pdfs.NAME are honoured (production value is
    # identical -- the facade re-exports pipeline.config;
    # SUBCONTRACTOR_PPP_SHEET_ID is facade-resident).
    import generate_weekly_pdfs as _gwp  # noqa: PLC0415
    SUBCONTRACTOR_PPP_SHEET_ID = _gwp.SUBCONTRACTOR_PPP_SHEET_ID
    TARGET_SHEET_ID = _gwp.TARGET_SHEET_ID
    if not wr_num:
        return []

    upload_tasks: list = []

    # Primary leg — every variant routes here, including
    # reduced_sub / reduced_sub_helper. The primary leg always runs
    # first so a missing-WR warning consistently mentions
    # TARGET_SHEET_ID first.
    primary_present = wr_num in target_map
    if primary_present:
        upload_tasks.append({
            'excel_path': excel_path,
            'filename': filename,
            'wr_num': wr_num,
            'target_row': target_map[wr_num],
            'target_sheet_id': TARGET_SHEET_ID,
            'variant': variant,
            'identifier': identifier,
            'file_identifier': file_identifier,
            'data_hash': data_hash,
            'week_raw': week_raw,
            'group_key': group_key,
        })
    else:
        # WR not on TARGET_SHEET_ID. Name the sheet id explicitly so
        # operators know which sheet to dedup / add the WR to (or to
        # check the source-side quarantine). Fires for both the
        # "map populated but WR absent" case and the "map empty —
        # PPP sheet unreachable / TEST_MODE" degraded case, since
        # both produce the same operator-actionable surface.
        logging.warning(
            f"⚠️ Work request {wr_num} not found in target sheet "
            f"{TARGET_SHEET_ID}"
        )

    # Second leg — only for reduced_sub variants per D-12 / SUB-03.
    # Phase 14 (D-14-06): 'reduced_sub_helper2' joins this tuple --
    # without it a subcontractor Helper #2 shadow file uploads to
    # TARGET_SHEET_ID only and the subcontractor never sees it on the
    # PPP sheet. No error is raised in that case (silent routing gap),
    # so this tuple membership is the ONLY guard against it.
    if variant in ('reduced_sub', 'reduced_sub_helper', 'reduced_sub_helper2'):
        if primary_present and wr_num in target_map_ppp:
            upload_tasks.append({
                'excel_path': excel_path,
                'filename': filename,
                'wr_num': wr_num,
                'target_row': target_map_ppp[wr_num],
                'target_sheet_id': SUBCONTRACTOR_PPP_SHEET_ID,
                'variant': variant,
                'identifier': identifier,
                'file_identifier': file_identifier,
                'data_hash': data_hash,
                'week_raw': week_raw,
                'group_key': group_key,
            })
        elif primary_present:
            # WR not on PPP sheet. Degrade gracefully — the primary
            # leg still runs (if it found the WR) and operators see
            # a sheet-specific WARNING with the PPP sheet id so they
            # can tell at a glance which sheet to update.
            logging.warning(
                f"⚠️ Work request {wr_num} not found in "
                f"subcontractor PPP target sheet "
                f"{SUBCONTRACTOR_PPP_SHEET_ID}"
            )

    return upload_tasks


# ---------------------------------------------------------------------------
# Upload time reserve / deadline (2026-12-21). PURE: no I/O, no clock
# reads, no module state -- the caller passes elapsed minutes / ``now``.
# TIME_BUDGET_MINUTES covers generation + the parallel upload phase + the
# post-upload hash flush; ``files_per_minute <= 0`` disables both the
# reserve and the deadline (exact legacy behaviour).
# ---------------------------------------------------------------------------

def reserve_file_count(files_generated: int, upload_legs: int) -> int:
    """Files the upload reserve must cover: the larger of the workbooks
    generated this run and the queued upload legs.

    A workbook can be generated with no upload task (the no-target-row
    gate failing open), yet the workflow's artifact-publish post-step
    still processes it; a ``reduced_sub`` group queues two legs for one
    workbook. Negative inputs count as 0.
    """
    return max(files_generated, upload_legs, 0)


def upload_reserve_minutes(
    queued_files: int, files_per_minute: float, base_minutes: float,
) -> float:
    """Minutes to hold back from generation for the files still to be
    uploaded / saved / published (see :func:`reserve_file_count`).

    ``0.0`` when there are none or the rate is ``<= 0`` (disabled);
    otherwise ``max(base_minutes, 0) + queued_files / files_per_minute``.
    """
    if queued_files <= 0 or files_per_minute <= 0:
        return 0.0
    return max(base_minutes, 0.0) + queued_files / files_per_minute


def generation_budget_stop_reason(
    elapsed_min: float, time_budget_minutes: float, reserve_min: float,
) -> str | None:
    """Why the group loop must stop now, or ``None`` to keep going.

    ``'budget'`` when the raw budget is spent (the legacy condition,
    checked first so its log line is unchanged); ``'reserve'`` when only
    ``elapsed_min + reserve_min`` reaches the budget.
    """
    if elapsed_min >= time_budget_minutes:
        return 'budget'
    if reserve_min > 0 and elapsed_min + reserve_min >= time_budget_minutes:
        return 'reserve'
    return None


# Hash-save allowance per queued file, in seconds, taken off the upload
# deadline so the sequential post-upload hash flush still fits inside
# TIME_BUDGET_MINUTES. Measured ~0.14 s per group (1,198 sequential
# upserts in ~171 s, 2026-12-21 scheduled production run); 0.25 is
# deliberately above that. A constant, not an env flag.
HASH_SAVE_SECONDS_PER_FILE = 0.25


# Publish allowance (2026-12-21). After Python exits, the workflow step
# "Publish artifacts to Supabase" processes every generated workbook
# (measured ~0.44 s per file: 1,197 files in 8 min 49 s, 2026-12-21
# scheduled production run); 0.5 is deliberately above that. It is a
# planning figure from one run, not a bound. The workflow separately
# limits the step to the time the job has left
# (scripts/publish_time_limit.py).
PUBLISH_SECONDS_PER_FILE = 0.5

# Part of the workflow's post-budget cushion that the publish step may
# use without moving the upload deadline. COUPLED to the 15-minute gap
# between the job's timeout-minutes (180) and TIME_BUDGET_MINUTES
# (165): the rest of that gap covers the Python tail after the hash
# flush (~6 min measured, bounded by nothing) and the other post-steps
# (~1 min). Revisit this if either workflow number changes. Below
# 960 publish files (8.0 min x 60 / 0.5 s) the publish term is 0.
PUBLISH_CUSHION_CREDIT_MINUTES = 8.0


def _nonneg_count(value: object) -> int:
    """Coerce *value* to a non-negative int; unusable values give 0."""
    try:
        return max(int(value), 0)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return 0


def upload_deadline(
    session_start: datetime.datetime,
    time_budget_minutes: float,
    github_actions_mode: bool,
    files_per_minute: float,
    queued_files: int,
    publish_files: int,
) -> datetime.datetime | None:
    """Latest moment an upload may START, or ``None`` when disabled.

    ``session_start + time_budget_minutes`` minus two allowances:

    * hash save: ``queued_files * HASH_SAVE_SECONDS_PER_FILE`` seconds,
      so the hash flush after the uploads still fits in the budget;
    * publish: ``publish_files * PUBLISH_SECONDS_PER_FILE`` seconds
      less ``PUBLISH_CUSHION_CREDIT_MINUTES`` (floored at 0), so the
      post-Python publish step still fits before the job limit.

    *publish_files* is the number of workbooks the publish step will
    process. A non-positive or unusable count is treated as 0. Below
    the credit threshold the publish term is 0 and the deadline is the
    hash-only deadline. Disabled (``None``) unless the time budget is
    set, the run is in GitHub Actions, and the reserve rate is ``> 0``.
    """
    if not (time_budget_minutes and github_actions_mode):
        return None
    if files_per_minute <= 0:
        return None
    queued = _nonneg_count(queued_files)
    publish = _nonneg_count(publish_files)
    hash_min = queued * HASH_SAVE_SECONDS_PER_FILE / 60.0
    publish_min = max(
        0.0,
        publish * PUBLISH_SECONDS_PER_FILE / 60.0
        - PUBLISH_CUSHION_CREDIT_MINUTES,
    )
    return session_start + datetime.timedelta(
        minutes=time_budget_minutes - hash_min - publish_min,
    )


def upload_deadline_passed(
    now: datetime.datetime, deadline: datetime.datetime | None,
) -> bool:
    """True when *deadline* is set and *now* is at or past it."""
    return deadline is not None and now >= deadline


# ── Ambiguous upload replies (Greptile + Copilot review, PR #128) ─────
# An upload answered with a 2xx whose body is not JSON may already be
# attached. Retrying the whole delete+upload then either deletes it (a
# row with no cached attachments is listed live, and the new file has
# the same clean name) or attaches a duplicate (the cached listing never
# shows it). The worker re-reads the row once instead and treats the
# upload as done when the file is there.

# Clock skew allowed between the runner and Smartsheet when telling the
# file this upload created from an older one with the same name.
UPLOAD_CONFIRM_SKEW_SECONDS: int = 120


class UploadUnconfirmedError(RuntimeError):
    """An upload got an unreadable 2xx and the row could not confirm it.

    Not a transient error, so the retry helper does not retry it: the
    upload is reported as an error, its hash is not saved, and the next
    run replaces whatever is on the row.
    """


def upload_may_have_committed(exc: BaseException) -> bool:
    """True when *exc* came from a reply whose upload may have succeeded.

    That is a 2xx with a non-JSON body (``MalformedResponseError``, or the
    SDK's ``json.JSONDecodeError`` for one labelled application/json), or
    such an error whose status is unknown. A non-2xx (e.g. an empty 503)
    attached nothing, so it is retried as before.
    """
    if isinstance(exc, MalformedResponseError):
        status = exc.status_code
    elif isinstance(exc, json.JSONDecodeError):
        status = json_error_http_status(exc)
    else:
        return False
    return status is None or 200 <= status <= 299


def find_committed_upload(
    client: Any,
    sheet_id: int,
    row_id: int,
    filename: str,
    *,
    started_at: datetime.datetime,
    known_ids: Iterable[Any] = (),
) -> Any | None:
    """Look for the attachment an ambiguous upload may have created.

    Lists the row's attachments once (with the shared retry) and returns
    an object shaped like the SDK's attach result (``.data`` is the
    attachment) for the newest attachment named *filename* that is not in
    *known_ids* and was created at or after *started_at* (to the second,
    like Smartsheet's timestamps). Returns None when there is none, so
    the upload did not commit and is safe to retry.

    Raises:
        UploadUnconfirmedError: the listing failed, or the only same-name
            attachment has no creation time or was created less than
            ``UPLOAD_CONFIRM_SKEW_SECONDS`` before *started_at*. That is
            either an older copy or this upload seen through two clocks
            that disagree, so it can be neither confirmed nor retried.
    """
    try:
        listing = smartsheet_call_with_retry(
            client.Attachments.list_row_attachments,
            sheet_id,
            row_id,
            include_all=True,
            label=f"confirm upload on row {row_id}",
        )
        attachments = list(getattr(listing, "data", None) or [])
    except Exception as exc:  # noqa: BLE001 -- any failure is "unconfirmed"
        raise UploadUnconfirmedError(
            f"could not re-read row {row_id} to confirm an upload whose "
            f"reply was unreadable: {_redact_exception_message(exc)}"
        ) from None
    known = {str(i) for i in known_ids if i is not None}
    started = started_at.replace(microsecond=0)
    cutoff = started - datetime.timedelta(
        seconds=UPLOAD_CONFIRM_SKEW_SECONDS)
    committed: list[tuple[datetime.datetime, Any]] = []
    unsure = False
    for attachment in attachments:
        if getattr(attachment, "name", None) != filename:
            continue
        if str(getattr(attachment, "id", None)) in known:
            continue
        created = getattr(attachment, "created_at", None)
        if not isinstance(created, datetime.datetime) or created.tzinfo is None:
            unsure = True
        elif created >= started:
            committed.append((created, attachment))
        elif created >= cutoff:
            unsure = True
    if committed:
        newest = max(committed, key=lambda pair: pair[0])[1]
        return SimpleNamespace(data=newest)
    if unsure:
        raise UploadUnconfirmedError(
            f"row {row_id} has an attachment with the uploaded name that "
            f"may be an older copy, so the upload cannot be confirmed"
        )
    return None
