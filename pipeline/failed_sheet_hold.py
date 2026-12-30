"""pipeline.failed_sheet_hold -- hold billing files a failed sheet feeds.

A source sheet that still fails after every retry (the per-call backoff in
``pipeline.retry`` plus the second try in ``pipeline.fetch``) leaves the
run without some or all of that sheet's rows. A billing file built from
what is left could be short, so the run must not generate, upload or
replace it. This module decides WHICH files that covers.

The failed sheet cannot be read, so the answer comes from what the last
completed run recorded for it in ``pipeline_memory.row_state``. That
record is trusted only when all three hold:

1. the sheet's live version (from discovery's bulk version check) still
   equals the version recorded with those rows, so nothing on it changed;
2. the newest ``run_ledger`` row is a ``success`` whose memory write was
   confirmed for every sheet (``notes.mem_confirmed``);
3. the recorded rows can be read back and there is at least one.

Then only the recorded Work Requests are held (``MODE_WRS``): every week
and every variant of each, because a missing row can also change which
variant another row of the same Work Request lands in. If any check fails
for any failed sheet, every file the run would have generated is held
(``MODE_ALL``). Unknown never means unaffected.

Nothing here calls Smartsheet, and nothing here calls Supabase unless a
sheet failed. Decisions only: ``pipeline.orchestrate`` applies them.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pipeline.config import _RE_SANITIZE_HELPER_NAME

__all__ = [
    "MODE_ALL",
    "MODE_NONE",
    "MODE_WRS",
    "NO_HOLD",
    "HoldScope",
    "log_scope",
    "registry_versions",
    "report_run_end",
    "resolve_hold_scope",
    "sanitized_wr",
]

MODE_NONE = "none"
MODE_WRS = "work_requests"
MODE_ALL = "all"


@dataclass(frozen=True)
class HoldScope:
    """What this run must hold because source sheets failed."""

    mode: str = MODE_NONE
    failed_sheet_ids: frozenset[Any] = frozenset()
    # Sanitized Work Requests held under MODE_WRS.
    wrs: frozenset[str] = frozenset()
    # Failed sheets whose recorded rows are proven current.
    proven_sheet_ids: frozenset[Any] = frozenset()
    # Why MODE_ALL was chosen (no row values).
    reason: str = field(default="", compare=False)

    @property
    def active(self) -> bool:
        """True when at least one source sheet failed."""
        return self.mode != MODE_NONE

    @property
    def holds_everything(self) -> bool:
        """True when the affected files could not be narrowed down."""
        return self.mode == MODE_ALL

    def holds(self, wr: str) -> bool:
        """True when a file of this (sanitized) Work Request is held."""
        if self.mode == MODE_ALL:
            return True
        return self.mode == MODE_WRS and wr in self.wrs


# A run whose source sheets all read cleanly.
NO_HOLD = HoldScope()


def sanitized_wr(raw: Any) -> str:
    """The Work Request token used in file names and ``row_state.wr``."""
    if raw is None:
        return ""
    return _RE_SANITIZE_HELPER_NAME.sub("_", str(raw).split(".")[0])[:50]


def _last_run_confirmed(ledger_rows: Any) -> bool:
    """True when the newest run saved every sheet's rows."""
    if not isinstance(ledger_rows, list) or not ledger_rows:
        return False
    newest = ledger_rows[0]
    if not isinstance(newest, dict) or newest.get("started_at") is None:
        return False
    notes = newest.get("notes")
    return (
        newest.get("status") == "success"
        and isinstance(notes, dict)
        and notes.get("mem_confirmed") is True
    )


def resolve_hold_scope(
    failed_sheet_ids: Iterable[Any],
    *,
    unchanged_sheet_ids: Iterable[Any],
    ledger_rows: Any,
    rows: Iterable[dict[str, Any]],
    correction_pairs: Callable[[], Iterable[tuple[str, str]]],
    read_recorded_wrs: Callable[[Any], set[str] | None],
) -> HoldScope:
    """Decide which files to hold. Never raises; errors hold everything.

    ``unchanged_sheet_ids``: sheets discovery proved unchanged this run.
    ``ledger_rows``: ``run_ledger`` rows, newest first, without this run.
    ``rows``: this run's rows (a failed sheet may have given a few).
    ``correction_pairs``: (WR, week) of every active reporting correction.
    Always held with a failed sheet, because ``row_state`` does not record
    the rows a correction recovers.
    ``read_recorded_wrs``: sheet id -> recorded Work Requests, or None.
    """
    failed = frozenset(failed_sheet_ids)
    if not failed:
        return NO_HOLD
    proven: set[Any] = set()
    try:
        if not _last_run_confirmed(ledger_rows):
            return HoldScope(
                MODE_ALL, failed,
                reason="the last run did not save every sheet's rows",
            )
        unchanged = set(unchanged_sheet_ids)
        wrs: set[str] = set()
        reason = ""
        for sheet_id in sorted(failed, key=str):
            if sheet_id not in unchanged:
                reason = reason or (
                    f"sheet {sheet_id} may have changed since the last run"
                )
                continue
            recorded = read_recorded_wrs(sheet_id)
            if not recorded:
                reason = reason or (
                    f"no saved rows could be read for sheet {sheet_id}"
                )
                continue
            wrs |= recorded
            proven.add(sheet_id)
        if reason:
            return HoldScope(
                MODE_ALL, failed, proven_sheet_ids=frozenset(proven),
                reason=reason,
            )
        wrs |= {
            sanitized_wr(row.get("Work Request #"))
            for row in rows
            if row.get("__source_sheet_id") in failed
        }
        wrs |= {sanitized_wr(wr) for wr, _week in correction_pairs()}
        return HoldScope(
            MODE_WRS, failed, frozenset(wrs), frozenset(proven)
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        return HoldScope(
            MODE_ALL, failed,
            reason=f"the check itself failed ({type(exc).__name__})",
        )


def registry_versions(
    scope: HoldScope,
    versions: dict[Any, int | None],
    watermarks: dict[Any, dict[str, Any]] | None,
) -> dict[Any, int | None]:
    """Sheet versions to save, keeping a proven sheet's recorded one.

    A failed sheet has no version from this run, and saving NULL would
    make the next failure of the same sheet unprovable. Its recorded rows
    still match the recorded version, so that version stays.
    """
    out = dict(versions)
    for sheet_id in scope.proven_sheet_ids:
        known = (watermarks or {}).get(sheet_id) or {}
        out[sheet_id] = known.get("last_sheet_version")
    return out


def _ids(scope: HoldScope) -> str:
    return ", ".join(sorted(str(sid) for sid in scope.failed_sheet_ids))


def log_scope(scope: HoldScope) -> None:
    """Log what will be held, right after the fetch."""
    if not scope.active:
        return
    if scope.holds_everything:
        logging.warning(
            "🧷 Failed source sheet(s) %s: cannot prove which billing "
            "files they feed (%s). Every file that would be generated "
            "this run is held.", _ids(scope), scope.reason,
        )
    else:
        logging.warning(
            "🧷 Failed source sheet(s) %s feed %d work request(s); only "
            "their billing files are held this run.",
            _ids(scope), len(scope.wrs),
        )


def report_run_end(
    scope: HoldScope,
    held: Iterable[tuple[str, str, str]],
    *,
    github_actions: bool,
) -> None:
    """Report the failed sheets and the held files once, at run end.

    The ERROR line reaches Sentry, so it carries sheet ids and counts
    only. The file list is a WARNING starting with the registered PII
    marker "Work request ", which keeps it in the Actions log and out of
    Sentry breadcrumbs.
    """
    if not scope.active:
        return
    files = sorted(held)
    logging.error(
        "🧷 %d source sheet(s) failed every read attempt (sheet ID %s); "
        "%d billing file(s) held: not generated, not uploaded, existing "
        "attachments kept. The next run that reads the sheet(s) "
        "generates them.",
        len(scope.failed_sheet_ids), _ids(scope), len(files),
    )
    for wr, week, variant in files:
        logging.warning(
            "Work request %s week %s %s held (source sheet failed)",
            wr, week, variant,
        )
    if github_actions:
        # A workflow annotation: the run itself stays green.
        print(
            "::warning title=Billing files held::"
            f"{len(scope.failed_sheet_ids)} source sheet(s) failed every "
            f"read attempt (sheet ID {_ids(scope)}); {len(files)} billing "
            "file(s) held until a run reads them.",
            flush=True,
        )
