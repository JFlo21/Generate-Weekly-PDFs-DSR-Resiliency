"""pipeline.failed_sheet_hold -- hold billing files a failed sheet feeds.

A source sheet that still fails after every retry (the per-call backoff in
``pipeline.retry`` plus the second try in ``pipeline.fetch``) leaves the
run without some or all of that sheet's rows. A billing file built from
what is left could be short, so the run must not generate, upload or
replace it. This module decides WHICH files that covers.

The failed sheet cannot be read, so the answer comes from what an earlier
run recorded for it in ``pipeline_memory.row_state``. Every successful run
stores, in ``run_ledger.notes[COMPLETE_READS_KEY]``, the sheet version of
each sheet whose rows it read completely AND saved, plus a fingerprint of
the rules that decide which rows count (``rules_fingerprint``). The record
is trusted only when all of these hold:

1. the newest run succeeded and lists the sheet, under today's rules;
2. the sheet's live version, read AFTER the failed tries, is still the
   listed one, so nothing on it changed;
3. the recorded rows can be read back and there is at least one.

Then only the recorded Work Requests are held (``MODE_WRS``): every week
and every variant of each, because a missing row can also change which
variant another row of the same Work Request lands in. If any check fails
for any failed sheet, every file the run would have generated is held
(``MODE_ALL``). Unknown never means unaffected.

No Smartsheet or Supabase call is made unless a sheet failed. Decisions
only: ``pipeline.orchestrate`` applies them.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline.observability import sentry_capture_failed_sheet_hold
from pipeline_memory.writer import _sanitized_wr

__all__ = [
    "COMPLETE_READS_KEY",
    "MODE_ALL",
    "MODE_NONE",
    "MODE_WRS",
    "NO_HOLD",
    "HoldScope",
    "complete_reads",
    "log_scope",
    "registry_read_times",
    "registry_versions",
    "report_no_rows",
    "report_run_end",
    "resolve_hold_scope",
    "rules_fingerprint",
    "sanitized_wr",
]

MODE_NONE = "none"
MODE_WRS = "work_requests"
MODE_ALL = "all"

# ``run_ledger.notes`` key written by ``complete_reads``.
COMPLETE_READS_KEY = "complete_sheet_reads"

_REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class HoldScope:
    """What this run must hold because source sheets failed."""

    mode: str = MODE_NONE
    failed_sheet_ids: frozenset[Any] = frozenset()
    # Sanitized Work Requests held under MODE_WRS.
    wrs: frozenset[str] = frozenset()
    # Failed sheets whose recorded rows are proven current -> version.
    proven_versions: dict[Any, int] = field(default_factory=dict)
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
    """The token ``row_state.wr`` holds for a raw Work Request value."""
    return _sanitized_wr({"Work Request #": raw})


def rules_fingerprint() -> str:
    """Fingerprint of what decides, besides the sheet, which rows count.

    ``row_state`` holds accepted rows only. A new rate, setting or code
    change can make a row billable without an edit on the sheet, so a
    record made under other rules may miss a Work Request. Covers the
    engine's source, the rate tables, the settings the fetch reads and how
    sheets are classified. Call it after discovery. Returns "" when it
    cannot be computed, which never matches a record.
    """
    try:
        import generate_weekly_pdfs as _gwp  # noqa: PLC0415
        from pipeline import pricing  # noqa: PLC0415

        # Any: the sheet-id sets are live proxies mypy cannot see.
        engine: Any = _gwp
        digest = hashlib.sha256()
        sources = [_REPO_ROOT / "generate_weekly_pdfs.py"]
        for package in ("pipeline", "pipeline_memory"):
            sources += sorted((_REPO_ROOT / package).rglob("*.py"))
        for path in sources:
            digest.update(str(path.relative_to(_REPO_ROOT)).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        # The parsed tables the fetch prices rows with, from its loaders.
        rates: list[Any] = [
            pricing.load_contract_rates(pricing.OLD_RATES_CSV),
            pricing.build_cu_to_group_mapping(pricing.OLD_RATES_CSV),
            pricing._SUBCONTRACTOR_RATES,
        ]
        if engine.RATE_CUTOFF_DATE:
            rates.append(
                pricing.load_new_contract_rates(pricing.NEW_RATES_CSV)
            )
        digest.update(
            json.dumps(rates, sort_keys=True, default=str).encode()
        )
        settings = [
            str(engine.RATE_CUTOFF_DATE),
            bool(engine.RATE_RECALC_SKIP_ORIGINAL_CONTRACT),
            bool(pricing.RATE_RECALC_WEEKLY_FALLBACK),
            bool(engine.SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED),
            bool(engine.SUBCONTRACTOR_RATE_VARIANTS_ENABLED),
            sorted(str(s) for s in engine.SUBCONTRACTOR_SHEET_IDS),
            sorted(str(s) for s in engine._FOLDER_DISCOVERED_ORIG_IDS),
        ]
        digest.update(json.dumps(settings).encode())
        return digest.hexdigest()[:16]
    except Exception as exc:  # noqa: BLE001 - never break a run
        logging.warning(
            "⚠️ Row rules fingerprint unavailable (%s); a failed source "
            "sheet would hold every changed billing file",
            type(exc).__name__,
        )
        return ""


def _recorded_reads(
    ledger_rows: Any, rules: str,
) -> tuple[dict[str, int], str]:
    """(sheet id -> version, "") from the newest run, or ({}, reason)."""
    newest = (
        ledger_rows[0]
        if isinstance(ledger_rows, list) and ledger_rows else None
    )
    notes = newest.get("notes") if isinstance(newest, dict) else None
    reads = notes.get(COMPLETE_READS_KEY) if isinstance(notes, dict) else None
    if (
        not isinstance(newest, dict)
        or newest.get("status") != "success"
        or newest.get("started_at") is None
        or not isinstance(reads, dict)
        or not isinstance(reads.get("versions"), dict)
    ):
        return {}, "the last run did not record which sheets it saved"
    if not rules or reads.get("rules") != rules:
        return {}, "rates, settings or code changed since the last run"
    return {
        str(sheet_id): version
        for sheet_id, version in reads["versions"].items()
        if isinstance(version, int)
    }, ""


def complete_reads(
    *,
    ledger_rows: Any,
    rules: str,
    versions: dict[Any, int | None],
    source_sheet_ids: Iterable[Any],
    failed_sheet_ids: Iterable[Any],
    rows_saved: bool,
) -> dict[str, Any]:
    """The ``run_ledger.notes`` record this run leaves for the next one.

    A sheet is listed when this run read all of it and ``rows_saved``
    (every sheet's rows reached ``row_state``). Any other sheet keeps the
    previous run's entry: it can only be used while the sheet is still at
    that version, and at that version its saved rows are still complete.
    Never raises; an empty record trusts nothing.
    """
    try:
        recorded, _reason = _recorded_reads(ledger_rows, rules)
        if rules and rows_saved:
            failed = set(failed_sheet_ids)
            for sheet_id in source_sheet_ids:
                version = versions.get(sheet_id)
                if sheet_id not in failed and isinstance(version, int):
                    recorded[str(sheet_id)] = version
        return {"rules": rules, "versions": recorded}
    except Exception as exc:  # noqa: BLE001 - never break a run
        logging.warning(
            "⚠️ Complete sheet reads not recorded (%s)", type(exc).__name__,
        )
        return {"rules": "", "versions": {}}


def resolve_hold_scope(
    failed_sheet_ids: Iterable[Any],
    *,
    ledger_rows: Any,
    rules: str,
    rows: Iterable[dict[str, Any]],
    correction_pairs: Callable[[], Iterable[tuple[str, str]]],
    read_live_version: Callable[[Any], int | None],
    read_recorded_wrs: Callable[[Any], set[str] | None],
) -> HoldScope:
    """Decide which files to hold. Never raises; errors hold everything.

    ``ledger_rows``: ``run_ledger`` rows, newest first, without this run.
    ``rules``: this run's ``rules_fingerprint``.
    ``rows``: this run's rows (a failed sheet may have given a few).
    ``correction_pairs``: (WR, week) of every active reporting correction.
    Always held with a failed sheet, because ``row_state`` does not record
    the rows a correction recovers.
    ``read_live_version``: sheet id -> version on Smartsheet now, or None.
    ``read_recorded_wrs``: sheet id -> recorded Work Requests, or None.
    """
    failed = frozenset(failed_sheet_ids)
    if not failed:
        return NO_HOLD
    try:
        recorded_versions, reason = _recorded_reads(ledger_rows, rules)
        proven: dict[Any, int] = {}
        wrs: set[str] = set()
        for sheet_id in sorted(failed, key=str):
            version = recorded_versions.get(str(sheet_id))
            if version is None:
                reason = reason or (
                    f"no complete read of sheet {sheet_id} is recorded"
                )
                continue
            live = read_live_version(sheet_id)
            if live is None:
                # Smartsheet is not answering; do not ask again for the
                # other failed sheets.
                reason = reason or (
                    f"the version of sheet {sheet_id} could not be read"
                )
                break
            if live != version:
                reason = reason or (
                    f"sheet {sheet_id} changed since its last complete read"
                )
                continue
            recorded = read_recorded_wrs(sheet_id)
            if not recorded:
                reason = reason or (
                    f"no saved rows could be read for sheet {sheet_id}"
                )
                continue
            wrs |= recorded
            proven[sheet_id] = version
        if reason:
            return HoldScope(
                MODE_ALL, failed, proven_versions=proven, reason=reason,
            )
        wrs |= {
            _sanitized_wr(row) for row in rows
            if row.get("__source_sheet_id") in failed
        }
        wrs |= {sanitized_wr(wr) for wr, _week in correction_pairs()}
        return HoldScope(MODE_WRS, failed, frozenset(wrs), proven)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return HoldScope(
            MODE_ALL, failed,
            reason=f"the check itself failed ({type(exc).__name__})",
        )


def registry_versions(
    scope: HoldScope, versions: dict[Any, int | None],
) -> dict[Any, int | None]:
    """Sheet versions to save, keeping a proven sheet's recorded one.

    A failed sheet has no version from this run. Saving NULL for a proven
    one would make the next discovery validate a sheet that is failing,
    and a sheet that fails validation stops the whole run.
    """
    return {**versions, **scope.proven_versions}


def registry_read_times(
    scope: HoldScope,
    capture_times: dict[Any, str],
    watermarks: dict[Any, dict[str, Any]] | None,
) -> dict[Any, str | None]:
    """Read times to save, keeping a failed sheet's last real read.

    The registry write before the fetch already stamped this run's time on
    every sheet, so the stored value is written back. The time of a read
    that failed would let a later incremental read skip edits made before
    it. None (never read) forces a full read.
    """
    out: dict[Any, str | None] = dict(capture_times)
    for sheet_id in scope.failed_sheet_ids:
        if sheet_id in out:
            stored = (watermarks or {}).get(sheet_id) or {}
            out[sheet_id] = (
                stored.get("last_full_read_at") or stored.get("last_read_at")
            )
    return out


def _ids(sheet_ids: Iterable[Any]) -> str:
    return ", ".join(sorted(str(sid) for sid in sheet_ids))


def log_scope(scope: HoldScope) -> None:
    """Log what will be held, right after the fetch."""
    if not scope.active:
        return
    if scope.holds_everything:
        logging.warning(
            "🧷 Failed source sheet(s) %s: cannot prove which billing "
            "files they feed (%s). Every file that would be generated "
            "this run is held.", _ids(scope.failed_sheet_ids), scope.reason,
        )
    else:
        logging.warning(
            "🧷 Failed source sheet(s) %s feed %d work request(s); only "
            "their billing files are held this run.",
            _ids(scope.failed_sheet_ids), len(scope.wrs),
        )


def _report(
    failed: frozenset[Any], outcome: str, *, github_actions: bool,
) -> None:
    """One log line, one Sentry event and one run-page warning.

    The log line is a WARNING on purpose: an ERROR would make the logging
    integration send its own event, with the caller's local variables
    (source rows) in its stack frames. The Sentry event is sent by a
    helper whose frames are scrubbed.
    """
    message = (
        f"{len(failed)} source sheet(s) failed every read attempt "
        f"(sheet ID {_ids(failed)}); {outcome}"
    )
    logging.warning("🧷 %s", message)
    sentry_capture_failed_sheet_hold(message)
    if github_actions:
        print(f"::warning title=Billing files held::{message}", flush=True)


def report_no_rows(
    failed_sheet_ids: Iterable[Any], *, github_actions: bool,
) -> None:
    """Report failed sheets when the run is left without a single row.

    The caller then stops the run, so no attachment changes.
    """
    failed = frozenset(failed_sheet_ids)
    if failed:
        _report(
            failed,
            "no billing row could be read, so the run stops. No billing "
            "file is generated and every attachment is kept.",
            github_actions=github_actions,
        )


def report_run_end(
    scope: HoldScope,
    held: Iterable[tuple[str, str, str]],
    *,
    github_actions: bool,
) -> None:
    """Report the failed sheets and the held files once, at run end.

    Sentry and the run page get sheet ids and counts only. The file list
    starts with the registered PII marker "Work request ", which keeps it
    in the Actions log and out of Sentry breadcrumbs.
    """
    if not scope.active:
        return
    files = sorted(held)
    _report(
        scope.failed_sheet_ids,
        f"{len(files)} billing file(s) held: not generated, existing "
        "attachments kept. The next run that reads the sheet(s) "
        "generates them.",
        github_actions=github_actions,
    )
    for wr, week, variant in files:
        logging.warning(
            "Work request %s week %s %s held (source sheet failed)",
            wr, week, variant,
        )
