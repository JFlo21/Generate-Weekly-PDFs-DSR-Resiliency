"""pipeline.attachment_listing -- bulk listing of one sheet's attachments.

One count probe and one bulk listing replace a ``list_row_attachments`` call
per row. ``pipeline.orchestrate`` (group loop, end-of-run cleanup) and
``pipeline.cleanup`` (reset purge) both use it. It lives in its own module
because ``orchestrate`` imports ``cleanup``: this module imports neither.

A memo filled here is keyed by row ID alone, so give each sheet its own.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import sentry_sdk

from pipeline.retry import as_rate_limit_error, smartsheet_call_with_retry

# Phase 11.1 (D-11.1-02): private ceiling for the bulk attachment-listing
# pre-seed below -- NOT a time budget, and deliberately unlike the retired
# ATTACHMENT_PREFETCH_MAX_MINUTES / ATTACHMENT_PREFETCH_FUTURE_TIMEOUT_SEC
# sub-budgets (D-11.1-03). Order of magnitude above the ~1,900-row
# skip-candidate scope (11.1-RESEARCH.md "Unresolved sizing risk"); at or
# above this probed total a sheet's bulk listing is skipped and today's
# shipped lazy per-row _live_row_attachments path is used instead
# (D-11.1-05 accepted residual risk).
_BULK_ATTACHMENT_LISTING_MAX_TOTAL_DEFAULT = 25000


def _parse_bulk_listing_ceiling(raw: Any) -> int:
    """Never-raising parse of ``BULK_ATTACHMENT_LISTING_MAX_TOTAL``.

    Evaluated at module import (directly below), i.e. BEFORE the pre-seed's
    own containment layers exist -- so a malformed operator value such as
    ``25k`` or ``25,000`` must degrade to the default with a WARNING, never
    raise and abort the scheduled billing run (PR #374 review; mirrors
    ``pipeline.snapshot_drift._int_env``). Well-formed integers, including
    ``0``, are honoured unchanged.
    """
    if raw is None:
        return _BULK_ATTACHMENT_LISTING_MAX_TOTAL_DEFAULT
    text = str(raw).strip()
    if not text:
        return _BULK_ATTACHMENT_LISTING_MAX_TOTAL_DEFAULT
    try:
        return int(text)
    except (TypeError, ValueError):
        logging.warning(
            f"⚠️ BULK_ATTACHMENT_LISTING_MAX_TOTAL={raw!r} is not an "
            f"integer -- using the default "
            f"{_BULK_ATTACHMENT_LISTING_MAX_TOTAL_DEFAULT} (D-11.1-05)."
        )
        return _BULK_ATTACHMENT_LISTING_MAX_TOTAL_DEFAULT


_BULK_ATTACHMENT_LISTING_MAX_TOTAL = _parse_bulk_listing_ceiling(
    os.getenv('BULK_ATTACHMENT_LISTING_MAX_TOTAL')
)


_ATTACHMENT_PARENT_TYPE_FALLBACK_WARNED = False


def _warn_attachment_parent_type_fallback() -> None:
    """Log ONCE when ``AttachmentParentType`` cannot be imported.

    Review fix (Phase 12 plan 02): the name-comparison fallback in
    ``_is_row_attachment`` reads every parent-type form the SDK is known
    to return, but it must never be silent -- the SDK breakage used to
    fail loudly at module import.
    """
    global _ATTACHMENT_PARENT_TYPE_FALLBACK_WARNED
    if _ATTACHMENT_PARENT_TYPE_FALLBACK_WARNED:
        return
    _ATTACHMENT_PARENT_TYPE_FALLBACK_WARNED = True
    logging.warning(
        "⚠️ smartsheet.models.enums AttachmentParentType import failed; "
        "_is_row_attachment is falling back to comparing the parent "
        "type's name (check the SDK version if attachments go missing)"
    )


def _is_row_attachment(att: Any) -> bool:
    """Return True only for a ROW-parent attachment (Phase 11.1, D-11.1-02).

    ``Attachment.parent_type`` is wrapped in the SDK's ``EnumeratedValue``
    (11.1-RESEARCH.md Pitfall 4), not a bare Python ``Enum`` -- comparing it
    against the real ``AttachmentParentType.ROW`` member is the
    verified-correct form against the installed smartsheet-python-sdk
    4.3.0. Also accepts the plain string spelling, so a future SDK
    representation change degrades to "not a row attachment" (fail-safe:
    no seeding) rather than risk mis-bucketing a SHEET- or COMMENT-parent
    attachment onto a row id. Pure, no I/O, never raises.

    WR-01 (Phase 12 plan 02): the deep ``smartsheet.models.enums``
    import lives here, function-local, mirroring
    ``pipeline/discovery.py``'s guarded function-local
    ``smartsheet.models.*`` import pattern, instead of the module
    preamble -- an SDK relocation now degrades this one helper (falls
    back to comparing the type's name) instead of breaking the
    production entry module's import.
    """
    parent_type = getattr(att, 'parent_type', None)
    if parent_type is None:
        return False
    try:
        from smartsheet.models.enums.attachment_parent_type import (
            AttachmentParentType,  # noqa: PLC0415
        )
    except Exception:  # defensive: SDK path unavailable
        _warn_attachment_parent_type_fallback()
        # A bare enum member never equals a string, so compare its name.
        # Missing it would record every row as having no attachments.
        return getattr(parent_type, 'name', parent_type) == 'ROW'
    return parent_type == AttachmentParentType.ROW or parent_type == 'ROW'


def _preseed_live_attachment_listings(
    client: Any, sheet_id: Any, row_ids: 'set[Any] | frozenset[Any]',
    memo: dict, *, raise_on_rate_limit: bool = False,
) -> tuple[int, int]:
    """Pre-seed the ``_live_row_attachments`` ``memo`` for every id in
    ``row_ids`` from two bulk sheet-level attachment listings, instead of
    paying one serial ``list_row_attachments`` call per skip-candidate row
    inside the group loop (Phase 11.1, D-11.1-02 -- run 33512477875 spent
    4425.8s at ~2.26 s/group after PR #373's per-row live existence
    confirmation added a serial call to the loop; the existence semantics
    stay correct here, only the call pattern changes).

    NEVER raises, unless ``raise_on_rate_limit`` is set: then a 429 that
    outlasted its waits, or one the SDK could not wait out because its body
    has no 4003 code, is raised as ``RateLimitExceededError``. The caller
    can then skip the sheet instead of making one call per row against the
    same limit.

    NEVER seeds a partial or unverified result for a sheet:
    on any probe failure, listing failure, or a probed total above
    ``_BULK_ATTACHMENT_LISTING_MAX_TOTAL``, nothing is seeded and every row
    on that sheet falls through to today's shipped lazy per-row
    ``_live_row_attachments`` path -- the fail-open-to-regenerate posture
    is unchanged (D-11.1-05).

    Returns ``(seeded_with_attachments, seeded_empty)`` -- the number of
    ids in ``row_ids`` freshly seeded with at least one attachment and the
    number freshly seeded with an empty list (for the per-sheet log line).
    """
    if not row_ids:
        return 0, 0

    with sentry_sdk.start_span(
        op="smartsheet.bulk_attachment_listing",
        name=f"Pre-seed live attachment listings: sheet {sheet_id}",
    ) as _span:
        try:
            _probe = smartsheet_call_with_retry(
                client.Attachments.list_all_attachments,
                sheet_id, page_size=1,
                label=f"attachment total_count probe sheet {sheet_id}",
            )
            _total = getattr(_probe, 'total_count', None)
            if _total is not None and not isinstance(_total, int):
                raise TypeError(
                    f"total_count is {type(_total).__name__}, not int"
                )
        except Exception as e:
            _limited = as_rate_limit_error(e) if raise_on_rate_limit else None
            if _limited is not None:
                _span.set_data("preseed_outcome", "rate_limited")
                raise _limited
            logging.warning(
                f"⚠️ Attachment total_count probe failed for sheet "
                f"{sheet_id} (Phase 11.1, non-fatal, seeding nothing): {e}"
            )
            _span.set_data("preseed_outcome", "probe_failed")
            return 0, 0

        logging.info(
            f"📎 Attachment total_count probe: sheet {sheet_id} = {_total}"
        )
        _span.set_data("total_count", _total)

        if (
            _total is not None
            and _total > _BULK_ATTACHMENT_LISTING_MAX_TOTAL
        ):
            logging.error(
                f"⚠️ Bulk attachment listing skipped for sheet "
                f"{sheet_id}: total_count {_total} exceeds the "
                f"{_BULK_ATTACHMENT_LISTING_MAX_TOTAL} ceiling (Phase "
                f"11.1, D-11.1-05). Remedy: the bounded per-skip-candidate "
                f"prefetch (option (b)) documented in 11.1-RESEARCH.md. "
                f"Falling back to today's lazy per-row path for this "
                f"sheet."
            )
            _span.set_data("preseed_outcome", "over_ceiling")
            return 0, 0

        try:
            _listing_result = smartsheet_call_with_retry(
                client.Attachments.list_all_attachments,
                sheet_id, include_all=True,
                label=f"bulk attachment listing sheet {sheet_id}",
            )
        except Exception as e:
            _limited = as_rate_limit_error(e) if raise_on_rate_limit else None
            if _limited is not None:
                _span.set_data("preseed_outcome", "rate_limited")
                raise _limited
            logging.warning(
                f"⚠️ Bulk attachment listing failed for sheet {sheet_id} "
                f"(Phase 11.1, non-fatal, seeding nothing): {e}"
            )
            _span.set_data("preseed_outcome", "listing_failed")
            return 0, 0

        _by_row: dict = {}
        for _att in (getattr(_listing_result, 'data', None) or []):
            if _is_row_attachment(_att) and _att.parent_id in row_ids:
                _by_row.setdefault(_att.parent_id, []).append(_att)

        seeded_with = 0
        seeded_empty = 0
        for _row_id in row_ids:
            _bucket = _by_row.get(_row_id, [])
            # setdefault is deliberate: an entry a live lookup already
            # placed in the memo must win over a bulk-derived one.
            _existing = memo.setdefault(_row_id, _bucket)
            if _existing is _bucket:
                if _bucket:
                    seeded_with += 1
                else:
                    seeded_empty += 1

        _span.set_data("seeded_with_attachments", seeded_with)
        _span.set_data("seeded_empty", seeded_empty)
        _span.set_data("preseed_outcome", "seeded")

    return seeded_with, seeded_empty
