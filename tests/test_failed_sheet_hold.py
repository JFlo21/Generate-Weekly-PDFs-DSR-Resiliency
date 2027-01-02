"""A source sheet that fails every read attempt holds only its files.

``EndToEndHoldTests`` drives the real ``orchestrate.main()`` (fetch,
grouping, Excel generation, upload, attachment cleanup) against an
in-memory Smartsheet and in-memory saved state, over several runs. Only
discovery and the outside services are faked. Everything is offline;
Work Request numbers are fictional.
"""
from __future__ import annotations

import contextlib
import datetime
import io
import logging
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

_TESTS = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS.parent
for _p in (str(_REPO_ROOT), str(_TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _foreman_notes_golden as golden  # noqa: E402
import sentry_sdk  # noqa: E402
from sentry_sdk.crons.consts import MonitorStatus  # noqa: E402
from sentry_sdk.integrations.logging import (  # noqa: E402
    LoggingIntegration,
)

import generate_weekly_pdfs as gwp  # noqa: E402
from pipeline import (  # noqa: E402
    config,
    discovery,
    fetch,
    observability,
    pricing,
)
from pipeline import failed_sheet_hold as fsh  # noqa: E402
from pipeline import foreman_notes as fn  # noqa: E402
from pipeline.cleanup import (  # noqa: E402
    cleanup_untracked_sheet_attachments,
)
from pipeline_memory import reader as mem_reader  # noqa: E402
from pipeline_memory import writer as mem_writer  # noqa: E402

SHEET_A, SHEET_B, SHEET_C = 7101, 7102, 7103
TARGET = 7900
WR_A = "90101"       # only on sheet A
WR_B = "90102"       # only on sheet B
WR_SHARED = "90103"  # on sheets A and B
WR_C = "90104"       # only on sheet C
ALL_WRS = [WR_A, WR_B, WR_SHARED, WR_C]
COLUMNS = {
    "Work Request #": 1, "Weekly Reference Logged Date": 2,
    "Snapshot Date": 3, "CU": 4, "Quantity": 5, "Units Total Price": 6,
    "Units Completed?": 7, "Foreman": 8, "Dept #": 9, "Job #": 10,
    "Work Type": 11, "Customer Name": 12, "Scope #": 13,
}
WR_RE = re.compile(r"WR_(\d+)_")
WEEK = "2026-07-26"
PPP_ROWS = 1_000_000  # added to a target row id on the PPP sheet


def _sentry_client(events: list[Any]) -> Any:
    """A Sentry client set up like production that keeps its events."""
    return sentry_sdk.Client(
        dsn="https://key@example.invalid/1",
        transport=lambda event: None,
        before_send=lambda event, _hint: events.append(
            observability._scrub_sheet_drop_frame_vars(event)),
        before_breadcrumb=observability.sentry_before_breadcrumb,
        attach_stacktrace=True, include_local_variables=True,
        integrations=[LoggingIntegration(
            level=logging.INFO, event_level=logging.ERROR)],
    )


class World:
    """In-memory Smartsheet plus the saved state between runs."""

    def __init__(self, ppp: int | None = None) -> None:
        self.sheets: dict[int, list[dict[str, Any]]] = {
            SHEET_A: [], SHEET_B: [], SHEET_C: [],
        }
        self.live_version = dict.fromkeys(self.sheets, 1)
        self.broken: set[int] = set()
        self.fail_next: dict[int, int] = {}
        self.no_version: set[int] = set()
        self.unsaved: set[int] = set()
        self.limited_to: set[int] | None = None
        self.after_discovery: Any = None
        self.ppp = ppp
        self.no_mapping = False
        self.audit_on = False
        self.reads: list[int] = []
        self.attachments: dict[int, list[NS]] = {
            int(wr) + offset: [] for wr in ALL_WRS
            for offset in (0, PPP_ROWS)
        }
        self.saved_rows: set[int] = set()
        self._next_id = 1
        # Supabase
        self.registry: dict[int, dict[str, Any]] = {}
        self.row_state: dict[int, set[str]] = {}
        self.hashes: dict[tuple, str] = {}
        self.ledger: list[dict[str, Any]] = []
        self.recorded_wr_reads: list[int] = []
        for sheet, wrs in (
            (SHEET_A, (WR_A, WR_SHARED)), (SHEET_B, (WR_B, WR_SHARED)),
            (SHEET_C, (WR_C,)),
        ):
            for wr in wrs:
                self.add_row(sheet, wr)
        self.live_version = dict.fromkeys(self.sheets, 1)

    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def add_row(self, sheet: int, wr: str) -> None:
        row_id = self.new_id()
        self.sheets[sheet].append({
            "id": row_id, "Work Request #": wr,
            "Weekly Reference Logged Date": WEEK,
            "Snapshot Date": "2026-07-21", "CU": "ZZ-1", "Quantity": 2,
            "Units Total Price": f"${50 + row_id}.00",
            "Units Completed?": True,
            "Foreman": "Pat Example", "Dept #": "520", "Job #": "J-1",
            "Work Type": "Install", "Customer Name": "Example Utility",
            "Scope #": "S-1",
        })
        self.live_version[sheet] += 1

    # -- Smartsheet ------------------------------------------------------
    def get_sheet(self, sheet_id: int, **kw: Any) -> NS:
        if sheet_id in (TARGET, self.ppp):
            offset = PPP_ROWS if sheet_id == self.ppp else 0
            return NS(
                columns=[NS(id=1, title="Work Request #")],
                rows=[NS(id=int(wr) + offset, cells=[
                    NS(column_id=1, value=wr, display_value=wr)
                ]) for wr in ALL_WRS],
            )
        # Count the row fetch only. The billing audit ("include") and the
        # parity check ("if_version_after") do their own reads.
        if "include" not in kw and "if_version_after" not in kw:
            self.reads.append(sheet_id)
        if self.fail_next.get(sheet_id, 0) > 0:
            self.fail_next[sheet_id] -= 1
            raise RuntimeError("temporary failure")
        if sheet_id in self.broken:
            raise RuntimeError("still failing")
        if kw.get("if_version_after") == self.live_version[sheet_id]:
            return NS(version=self.live_version[sheet_id], rows=None)
        return NS(version=self.live_version[sheet_id], rows=[
            NS(id=row["id"], modified_at=None, cells=[
                NS(column_id=cid, value=row.get(name), display_value=None)
                for name, cid in COLUMNS.items()
            ]) for row in self.sheets[sheet_id]
        ])

    def get_sheet_version(self, sheet_id: int) -> NS:
        if sheet_id in self.no_version:
            raise RuntimeError("still failing")
        return NS(version=self.live_version[sheet_id])

    def attach(self, _sheet: int, row_id: int, spec: tuple) -> NS:
        att = NS(id=self.new_id(), name=spec[0])
        self.attachments[row_id].append(att)
        return NS(data=att)

    def list_attachments(self, _sheet: int, row_id: int) -> NS:
        return NS(data=list(self.attachments[row_id]))

    def delete_attachment(self, _sheet: int, att_id: int) -> None:
        for row_id, atts in self.attachments.items():
            self.attachments[row_id] = [a for a in atts if a.id != att_id]

    def client(self) -> mock.MagicMock:
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = self.get_sheet
        client.Sheets.get_sheet_version.side_effect = (
            self.get_sheet_version)
        att = client.Attachments
        att.attach_file_to_row.side_effect = self.attach
        att.list_row_attachments.side_effect = self.list_attachments
        att.delete_attachment.side_effect = self.delete_attachment
        att.list_all_attachments.side_effect = RuntimeError("no bulk list")
        return client

    def names(self, wr: str) -> list[str]:
        return sorted(a.name for a in self.attachments[int(wr)])

    # -- discovery (its version check only) ------------------------------
    def discover(self, _client: Any) -> list[dict[str, Any]]:
        discovery._set_last_discovery_skip_sids([
            sid for sid, version in self.live_version.items()
            if self.registry.get(sid, {}).get("last_sheet_version")
            == version
        ])
        if self.after_discovery is not None:
            self.after_discovery()
            self.after_discovery = None
        return [
            {"id": sid, "name": f"Sheet {sid}",
             "column_mapping": dict(COLUMNS)} for sid in self.sheets
            if self.limited_to is None or sid in self.limited_to
        ]

    # -- Supabase --------------------------------------------------------
    def memory_reader(self) -> mock.MagicMock:
        def by_wr(wrs: Any) -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for (wr, week, variant, ident), digest in self.hashes.items():
                if wr in wrs:
                    out.setdefault(wr, []).append({
                        "week_ending": week, "variant": variant,
                        "identifier": ident, "content_hash": digest,
                    })
            return out

        def recorded(sheet_id: int) -> set[str]:
            self.recorded_wr_reads.append(sheet_id)
            return set(self.row_state.get(sheet_id, set()))

        reader = mock.MagicMock()
        reader.get_sheet_watermarks.side_effect = lambda _ids: {
            sid: dict(row) for sid, row in self.registry.items()
        }
        reader.get_last_run_ledger_status.side_effect = (
            lambda: self.ledger[0] if self.ledger else None)
        reader.map_affected_to_sheets.side_effect = lambda pairs: {
            sid for sid, wrs in self.row_state.items()
            if not self.no_mapping and wrs & {wr for wr, _week in pairs}
        }
        reader.get_recent_run_ledger_rows.side_effect = (
            lambda _n: list(self.ledger))
        reader.get_group_state_attachments_by_wr.return_value = {}
        reader.get_group_state_content_hashes_by_wr.side_effect = by_wr
        reader.get_row_state_wrs.side_effect = recorded
        return reader

    def memory_writer(self) -> mock.MagicMock:
        def rows(sheet_id: int, _run: str, bucket: list) -> dict[str, Any]:
            if sheet_id in self.unsaved:
                return {"status": "errored", "affected": set(),
                        "rows_errored": len(bucket)}
            self.row_state.setdefault(sheet_id, set()).update(
                str(r["Work Request #"]) for r in bucket)
            new = {
                (str(r["Work Request #"]), WEEK) for r in bucket
                if r["__row_id"] not in self.saved_rows}
            self.saved_rows.update(r["__row_id"] for r in bucket)
            return {"status": "ok", "affected": new, "rows_errored": 0}

        def registry(sheets: list, _run: str, _kind: Any, versions: dict,
                     capture_times: dict, **_kw: Any) -> None:
            for sheet in sheets:
                self.registry[sheet["id"]] = {
                    "last_sheet_version": versions.get(sheet["id"]),
                    "column_mapping": sheet["column_mapping"],
                    "last_read_at": capture_times[sheet["id"]],
                    "last_full_read_at": capture_times[sheet["id"]],
                    "read_at": capture_times[sheet["id"]],
                }

        def groups(records: list, _run: str) -> None:
            for r in records:
                self.hashes[(
                    r["wr"], str(r["week_ending"]), r["variant"],
                    r["identifier"],
                )] = r["content_hash"]

        def finish(_run: str, **counters: Any) -> None:
            self.ledger.insert(0, {
                "run_id": _run, "started_at": "2026-07-27T00:00:00Z",
                "finished_at": "2026-07-27T01:00:00Z",
                "status": counters.pop("status", "success"),
                "notes": counters,
            })

        writer = mock.MagicMock()
        writer.resolve_run_id.return_value = "run-1"
        writer.run_ledger_start.return_value = True
        writer.UPSERT_CONFIRMED_STATUSES = (
            mem_writer.UPSERT_CONFIRMED_STATUSES)
        writer._sanitized_wr = mem_writer._sanitized_wr
        writer._coerce_date = mem_writer._coerce_date
        writer.upsert_rows_bulk_result.side_effect = rows
        writer.upsert_sheet_registry.side_effect = registry
        writer.upsert_group_state.side_effect = groups
        writer.run_ledger_finish.side_effect = finish
        return writer


class EndToEndHoldTests(unittest.TestCase):
    def setUp(self) -> None:
        fn.reset_state()
        self.addCleanup(fn.reset_state)
        self.addCleanup(discovery._set_last_discovery_skip_sids, [])
        self.world = World()

    def run_once(
        self, *, incremental: bool = False,
        engine: dict[str, Any] | None = None, **overrides: Any,
    ) -> NS:
        """One full pipeline run; what it uploaded, logged, reported."""
        from pipeline import orchestrate as orch

        world = self.world
        before = {
            a.id for atts in world.attachments.values() for a in atts}
        world.reads.clear()
        world.recorded_wr_reads.clear()
        audit = mock.MagicMock()
        audit.any_flag_enabled.return_value = world.audit_on
        audit.lookup_group_hash.return_value = None
        checkin, stdout = mock.MagicMock(), io.StringIO()
        alert = mock.MagicMock()
        excel = mock.MagicMock(side_effect=orch.generate_excel)
        values: list[tuple[Any, str, Any]] = [
            (config, "TEST_MODE", False), (gwp, "TEST_MODE", False),
            (orch, "API_TOKEN", "fake-token"),
            (gwp, "SENTRY_DSN", "https://key@example.invalid/1"),
            (gwp, "BILLING_AUDIT_AVAILABLE", world.audit_on),
            (gwp, "_billing_audit_writer", audit),
            (gwp, "RATE_CUTOFF_DATE", None),
            (gwp, "TARGET_SHEET_ID", TARGET),
            (orch, "TARGET_SHEET_ID", TARGET),
            (gwp, "PRIMARY_CLAIM_ATTRIBUTION_ENABLED", False),
            (gwp, "SUBCONTRACTOR_PPP_SHEET_ID", world.ppp),
            (orch, "SKIP_UPLOAD", False), (orch, "PARALLEL_WORKERS", 1),
            (orch, "RUN_MEMORY_WRITE_ENABLED", True),
            (orch, "GITHUB_ACTIONS_MODE", True),
            (orch, "RUN_MEMORY_INCREMENTAL_ENABLED", incremental),
            (orch, "_mem_writer", world.memory_writer()),
            (orch, "_mem_reader", world.memory_reader()),
            (orch, "capture_checkin", checkin),
            (orch, "generate_excel", excel),
            (fsh, "sentry_capture_failed_sheet_hold", alert),
        ]
        values += [(orch, name, value) for name, value in overrides.items()]
        values += [(gwp, *item) for item in (engine or {}).items()]
        with contextlib.ExitStack() as stack:
            out = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(golden.pinned_env(output_folder=out))
            if incremental:
                stack.enter_context(mock.patch.dict(
                    os.environ, {"EXECUTION_TYPE": "production_frequent"}))
            for module, name, value in values:
                stack.enter_context(mock.patch.object(module, name, value))
            stack.enter_context(mock.patch.object(
                orch, "_sentry_cron_checkin_start", return_value="c1"))
            stack.enter_context(mock.patch.object(
                orch.smartsheet, "Smartsheet",
                return_value=world.client()))
            stack.enter_context(mock.patch.object(
                orch, "discover_source_sheets", side_effect=world.discover))
            stack.enter_context(sentry_sdk.isolation_scope())
            stack.enter_context(contextlib.redirect_stdout(stdout))
            exit_code: Any = 0
            with self.assertLogs(level="INFO") as logs:
                try:
                    orch.main()
                except SystemExit as exc:
                    exit_code = exc.code
        audited: dict[str, set[int]] = {}
        for call in audit.emit_run_fingerprint.call_args_list:
            audited.setdefault(call.kwargs["wr"], set()).add(
                call.kwargs["total_count"])
        uploaded = sorted(
            WR_RE.match(a.name).group(1)  # type: ignore[union-attr]
            for atts in world.attachments.values() for a in atts
            if a.id not in before)
        return NS(
            uploaded=uploaded,
            built=sorted(str(c.args[1][0]["Work Request #"])
                         for c in excel.call_args_list),
            row_counts={
                str(c.args[1][0]["Work Request #"]): len(c.args[1])
                for c in excel.call_args_list},
            audited=audited,
            records=logs.records,
            text="\n".join(r.getMessage() for r in logs.records),
            stdout=stdout.getvalue(),
            checkin=checkin.call_args.kwargs["status"],
            alerts=alert.call_count,
            exit_code=exit_code,
            alert_text=repr(alert.call_args_list),
            reads=sorted(world.reads),
            recorded_reads=list(world.recorded_wr_reads),
        )

    def _baseline(self) -> None:
        first = self.run_once()
        self.assertEqual(first.uploaded, ALL_WRS)
        self.assertEqual(first.exit_code, 0)

    def _change_all(self) -> None:
        """Every work request gets a new row on a sheet that works."""
        self.world.add_row(SHEET_A, WR_A)
        self.world.add_row(SHEET_A, WR_SHARED)
        self.world.add_row(SHEET_C, WR_C)

    def test_clean_run_reads_each_sheet_once_and_holds_nothing(self) -> None:
        self._baseline()
        self._change_all()
        run = self.run_once()
        self.assertEqual(run.uploaded, [WR_A, WR_SHARED, WR_C])
        self.assertEqual(run.reads, [SHEET_A, SHEET_B, SHEET_C])
        self.assertEqual(run.recorded_reads, [])
        self.assertNotIn("source sheet failed", run.text)
        self.assertNotIn("::warning", run.stdout)
        self.assertEqual(run.checkin, MonitorStatus.OK)

    def test_second_try_recovers_the_sheet(self) -> None:
        self._baseline()
        self._change_all()
        self.world.fail_next[SHEET_B] = 1
        run = self.run_once()
        self.assertEqual(run.uploaded, [WR_A, WR_SHARED, WR_C])
        self.assertEqual(run.reads, [SHEET_A, SHEET_B, SHEET_B, SHEET_C])
        self.assertEqual(run.checkin, MonitorStatus.OK)
        self.assertEqual(
            [r for r in run.records if r.levelname == "ERROR"], [])

    def test_only_the_failed_sheets_files_are_held(self) -> None:
        self._baseline()
        before = {wr: self.world.names(wr) for wr in ALL_WRS}
        hashes = dict(self.world.hashes)
        self._change_all()
        self.world.broken.add(SHEET_B)

        run = self.run_once()

        # WR_SHARED also has rows on the healthy sheet A: built from those
        # alone it would be short, so it is held. WR_A and WR_C are not.
        self.assertEqual(run.uploaded, [WR_A, WR_C])
        self.assertEqual(run.built, [WR_A, WR_C])
        for wr in (WR_B, WR_SHARED):
            self.assertEqual(self.world.names(wr), before[wr])
            key = next(k for k in hashes if k[0] == wr)
            self.assertEqual(self.world.hashes[key], hashes[key])
        self.assertEqual(run.checkin, MonitorStatus.ERROR)
        self.assertIn("::warning title=Billing files held", run.stdout)

    def _add_older_copy(self, wr: str) -> str:
        """A duplicate the sheet-wide cleanup removes on a clean run."""
        name = f"WR_{wr}_WeekEnding_072626_000001_{'0' * 16}.xlsx"
        self.world.attachments[int(wr)].insert(0, NS(
            id=self.world.new_id(), name=name, created_at=None))
        return name

    def test_cleanup_leaves_a_failed_sheets_attachments_alone(self) -> None:
        self._baseline()
        copies = {wr: self._add_older_copy(wr) for wr in (WR_B, WR_C)}
        self.world.broken.add(SHEET_B)
        self.run_once()
        self.assertIn(copies[WR_B], self.world.names(WR_B))
        self.assertNotIn(copies[WR_C], self.world.names(WR_C))
        self.world.broken.clear()
        self.run_once()
        self.assertNotIn(copies[WR_B], self.world.names(WR_B))

    def test_cleanup_is_skipped_when_the_files_are_unknown(self) -> None:
        self._baseline()
        copy = self._add_older_copy(WR_C)
        self.world.row_state.pop(SHEET_B)
        self.world.broken.add(SHEET_B)
        self.run_once()
        self.assertIn(copy, self.world.names(WR_C))

    def test_no_target_sheet_is_cleaned_when_the_files_are_unknown(
        self,
    ) -> None:
        from pipeline import orchestrate as orch

        self.world = World(ppp=TARGET + 1)
        with mock.patch.object(
            orch, "cleanup_untracked_sheet_attachments",
        ) as cleanup:
            self._baseline()
            self.assertEqual(
                [c.args[1] for c in cleanup.call_args_list],
                [TARGET, TARGET + 1])
            cleanup.reset_mock()
            self.world.row_state.pop(SHEET_B)
            self.world.broken.add(SHEET_B)
            self.run_once()
            cleanup.assert_not_called()

    # -- Copilot review of f465cb7 (PR #468), one group per finding -------
    def test_rate_file_error_never_carries_rows_to_sentry(self) -> None:
        # Finding 1. The rate file has no "Compatible Unit Group" column.
        # An incremental run loads the rates a second time, while the rows
        # of its first read are in the calling frame.
        for incremental in (False, True):
            with self.subTest(incremental=incremental), (
                tempfile.TemporaryDirectory()
            ) as tmp:
                self.world = World()
                self._baseline()
                self._change_all()
                rates = Path(tmp) / "old.csv"
                rates.write_text(
                    "CU,Install Price,Removal Price,Transfer Price\n"
                    "ZZ-9,1,1,1\n", encoding="utf-8")
                events: list[Any] = []
                with mock.patch.object(
                    fn, "mapping_enabled", return_value=False,
                ), mock.patch.object(
                    fetch, "OLD_RATES_CSV", str(rates),
                ), mock.patch.object(
                    pricing, "OLD_RATES_CSV", str(rates),
                ), sentry_sdk.isolation_scope() as iso:
                    iso.set_client(_sentry_client(events))
                    run = self.run_once(
                        incremental=incremental,
                        engine={
                            "RATE_CUTOFF_DATE": datetime.date(2031, 1, 1)})
                sent = [e for e in events if "for mapping" in repr(
                    e.get("logentry"))]
                self.assertEqual(len(sent), 1)
                self.assertIn("build_cu_to_group_mapping", repr(sent))
                self.assertNotIn("Pat Example", repr(sent))
                self.assertEqual(
                    "PHASE 2a/2b complete" in run.text, incremental)

    def test_partly_read_sheet_never_carries_rows_to_sentry(self) -> None:
        self._baseline()
        price = self.world.sheets[SHEET_B][1]["Units Total Price"]
        real, events = fetch.parse_price, []

        def parse(value: Any) -> float:
            if value == price:
                raise ValueError("bad row")
            return real(value)

        with mock.patch.object(
            fn, "mapping_enabled", return_value=False,
        ), mock.patch.object(
            fetch, "parse_price", parse,
        ), sentry_sdk.isolation_scope() as iso:
            iso.set_client(_sentry_client(events))
            self.run_once()
        sent = [e for e in events if "Error processing sheet" in repr(
            e.get("logentry"))]
        self.assertEqual(len(sent), 1)
        self.assertIn("_fetch_and_process_sheet", repr(sent))
        self.assertNotIn("Pat Example", repr(sent))

    def test_authorization_summary_never_carries_rows_to_sentry(self) -> None:
        # Greptile, PR #468: the summary is logged where the rows of every
        # sheet that did read are still in the frame.
        self._baseline()
        real, events, tries = self.world.get_sheet, [], []

        def refused_once(sheet_id: int, **kw: Any) -> NS:
            if sheet_id == SHEET_B:
                tries.append(sheet_id)
                raise RuntimeError(
                    '"statusCode": 403' if len(tries) == 1 else "timeout")
            return real(sheet_id, **kw)

        with mock.patch.object(
            fn, "mapping_enabled", return_value=False,
        ), mock.patch.object(
            self.world, "get_sheet", refused_once,
        ), sentry_sdk.isolation_scope() as iso:
            iso.set_client(_sentry_client(events))
            self.run_once()
        sent = [e for e in events if "failed with 401/403" in repr(
            e.get("logentry"))]
        self.assertEqual(len(sent), 1)
        self.assertIn("get_all_source_rows", repr(sent))
        self.assertNotIn("Pat Example", repr(sent))

    def test_new_folder_sheet_makes_a_record_untrusted(self) -> None:
        # Finding 2. Sheet B is in the static subcontractor list all along
        # and only the folder listing changes.
        with mock.patch.object(
            discovery, "SUBCONTRACTOR_SHEET_IDS", {SHEET_B},
        ), mock.patch.object(
            discovery, "_FOLDER_DISCOVERED_SUB_IDS", set(),
        ):
            self._baseline()
            self.world.add_row(SHEET_C, WR_C)
            self.world.broken.add(SHEET_B)
            with mock.patch.object(
                discovery, "_FOLDER_DISCOVERED_SUB_IDS", {SHEET_B},
            ):
                run = self.run_once()
        self.assertEqual(run.uploaded, [])
        self.assertIn("rates, settings or code changed", run.text)

    def test_incremental_fallback_reads_the_failed_sheet_again(self) -> None:
        # Finding 3. Sheet B fails the first read, then PHASE 2a gives up.
        # The full read that follows decides: its result replaces every
        # row, so a sheet it reads is complete and one it cannot is held.
        from pipeline import orchestrate as orch

        real = orch._run_memory_write_phase

        def gives_up(how: str) -> Any:
            calls: list[int] = []

            def write(*args: Any) -> dict[str, Any]:
                calls.append(1)
                if len(calls) > 1:
                    return real(*args)
                self.assertEqual(
                    fetch.get_last_full_read_failed_sheet_ids(), {SHEET_B})
                if how == "raises":
                    raise RuntimeError("memory down")
                result = real(*args)
                if how == "unconfirmed":
                    result["memory_confirmed"] = False
                return result
            return write

        for how in ("raises", "unconfirmed", "no sheets mapped"):
            for recovers in (True, False):
                with self.subTest(how, recovers=recovers):
                    world = self.world = World()
                    self._baseline()
                    self._change_all()
                    # No saved version: read whole in PHASE 2a.
                    world.registry.pop(SHEET_B)
                    if recovers:
                        world.add_row(SHEET_B, WR_B)
                        world.fail_next[SHEET_B] = 2
                    else:
                        world.broken.add(SHEET_B)
                    world.no_mapping = how == "no sheets mapped"
                    run = self.run_once(
                        incremental=True,
                        _run_memory_write_phase=gives_up(how))
                    self.assertIn("fell back to full mode", run.text)
                    if recovers:
                        self.assertEqual(run.uploaded, ALL_WRS)
                        self.assertEqual(run.row_counts, {
                            WR_A: 2, WR_B: 2, WR_SHARED: 3, WR_C: 2})
                        self.assertEqual(run.checkin, MonitorStatus.OK)
                    else:
                        self.assertEqual(run.uploaded, [WR_A, WR_C])
                        self.assertEqual(run.checkin, MonitorStatus.ERROR)

    def test_unchanged_hash_on_part_of_the_rows_is_not_final(self) -> None:
        # Finding 4. Sheet B's first row for WR_SHARED is missing, so the
        # rows that are left hash like the published file.
        for seen_before in (False, True):
            for incremental in (False, True):
                with self.subTest(
                    seen_before=seen_before, incremental=incremental,
                ):
                    world = self.world = World()
                    world.sheets[SHEET_B] = [
                        r for r in world.sheets[SHEET_B]
                        if r["Work Request #"] != WR_SHARED]
                    self._baseline()
                    before = world.names(WR_SHARED)
                    world.add_row(SHEET_B, WR_SHARED)
                    if seen_before:
                        # Sheet A fails: B's row is saved, the file waits.
                        world.broken = {SHEET_A}
                        self.assertEqual(self.run_once().uploaded, [])
                    world.broken = {SHEET_B}
                    failed = self.run_once()
                    self.assertIn(
                        "Skip (unchanged + attachment exists) primary WR "
                        + WR_SHARED, failed.text)
                    self.assertEqual(failed.uploaded, [])
                    self.assertEqual(world.names(WR_SHARED), before)
                    world.broken = set()
                    clean = self.run_once(incremental=incremental)
                    self.assertEqual(
                        "PHASE 2a/2b complete" in clean.text, incremental)
                    self.assertEqual(clean.uploaded, [WR_SHARED])
                    self.assertEqual(clean.row_counts, {WR_SHARED: 2})

    def test_unchanged_file_records_no_audit_from_part_of_the_rows(
        self,
    ) -> None:
        # Finding 4, side effect. WR_SHARED has a primary file (sheet A)
        # and a VAC crew file (sheet B). With B missing, the unchanged
        # primary file must not record the week as if A were all of it.
        vac = {
            "VAC Crew Helping?": 21, "Vac Crew Completed Unit?": 22,
            "VAC Crew Dept #": 23, "Vac Crew Job #": 24,
        }
        with mock.patch.dict(COLUMNS, vac):
            for row in self.world.sheets[SHEET_B]:
                if row["Work Request #"] == WR_SHARED:
                    row.update({
                        "VAC Crew Helping?": "Vic Example",
                        "Vac Crew Completed Unit?": True,
                        "VAC Crew Dept #": "521", "Vac Crew Job #": "J-2",
                    })
            self.world.audit_on = True
            first = self.run_once()
            self.assertEqual(first.audited[WR_SHARED], {2})
            self.world.broken.add(SHEET_B)
            run = self.run_once()
            self.assertIn(WR_A, run.audited)
            self.assertNotIn(WR_SHARED, run.audited)
            self.world.broken.clear()
            self.assertEqual(self.run_once().audited[WR_SHARED], {2})

    def test_ppp_cleanup_keeps_reduced_files_of_a_failed_sheet(self) -> None:
        # Finding 5, with the real cleanup and history not kept.
        self.world = World(ppp=TARGET + 1)
        world = self.world
        self._baseline()
        both = [
            f"WR_{WR_B}_WeekEnding_072626_{stamp}_ReducedSub_User_"
            f"Pat_Example_{'a' * 16}.xlsx" for stamp in ("110000", "120000")]
        row_id = int(WR_B) + PPP_ROWS

        def after_run() -> list[str]:
            world.attachments[row_id] = [
                NS(id=world.new_id(), name=name, created_at=None)
                for name in both]
            self.run_once(engine={"KEEP_HISTORICAL_WEEKS": False})
            return [a.name for a in world.attachments[row_id]]

        # Control: with every sheet read, this cleanup deletes the older one.
        self.assertEqual(after_run(), both[1:])
        world.broken.add(SHEET_B)
        self.assertEqual(after_run(), both)  # affected files known
        world.row_state.pop(SHEET_B)
        self.assertEqual(after_run(), both)  # affected files unknown

    def test_logs_name_the_sheet_and_files_without_wr_in_errors(self) -> None:
        self._baseline()
        self._change_all()
        self.world.broken.add(SHEET_B)
        run = self.run_once()
        errors = [r.getMessage() for r in run.records
                  if r.levelname == "ERROR"]
        self.assertEqual(run.alerts, 1)
        self.assertIn(str(SHEET_B), run.alert_text)
        self.assertIn("1 billing file(s) held", run.alert_text)
        for wr in ALL_WRS:
            self.assertNotIn(
                wr, "\n".join(errors) + run.stdout + run.alert_text)
        self.assertIn(
            f"Work request {WR_SHARED} week 072626 primary held", run.text)
        self.assertIn("1 held (source sheet failed)", run.text)

    def test_next_clean_run_generates_the_held_files(self) -> None:
        self._baseline()
        self._change_all()
        self.world.broken.add(SHEET_B)
        self.run_once()
        self.world.broken.clear()
        run = self.run_once()
        self.assertEqual(run.uploaded, [WR_SHARED])
        self.assertEqual(run.checkin, MonitorStatus.OK)
        self.assertEqual(self.run_once().uploaded, [])

    def test_sheet_failing_twice_in_a_row_still_holds_only_its_files(
        self,
    ) -> None:
        self._baseline()
        self.world.broken.add(SHEET_B)
        self.assertEqual(self.run_once().uploaded, [])
        self._change_all()
        self.assertEqual(self.run_once().uploaded, [WR_A, WR_C])

    def _assert_everything_held(self) -> NS:
        before = {wr: self.world.names(wr) for wr in ALL_WRS}
        run = self.run_once()
        self.assertEqual(run.uploaded, [])
        self.assertEqual(run.built, [])
        self.assertEqual(
            {wr: self.world.names(wr) for wr in ALL_WRS}, before)
        self.assertIn("cannot prove which billing files", run.text)
        self.assertEqual(run.checkin, MonitorStatus.ERROR)
        return run

    def test_changed_failed_sheet_holds_every_changed_file(self) -> None:
        # The new row may belong to any work request, so nothing the saved
        # rows say can clear another file.
        self._baseline()
        self._change_all()
        self.world.add_row(SHEET_B, WR_C)
        self.world.broken.add(SHEET_B)
        self._assert_everything_held()
        # Everything held, and the unread row, arrives on the next run.
        self.world.broken.clear()
        self.assertEqual(self.run_once().uploaded, [WR_A, WR_SHARED, WR_C])

    def test_missing_saved_rows_hold_every_changed_file(self) -> None:
        self._baseline()
        self._change_all()
        self.world.row_state.pop(SHEET_B)
        self.world.broken.add(SHEET_B)
        self._assert_everything_held()

    def test_reset_run_deletes_nothing_and_builds_the_rest(self) -> None:
        self._baseline()
        before = {wr: self.world.names(wr) for wr in ALL_WRS}
        self.world.broken.add(SHEET_B)
        run = self.run_once(RESET_HASH_HISTORY=True)
        self.assertEqual(run.built, [WR_A, WR_C])
        self.assertIn("RESET_* purge skipped", run.text)
        self.assertEqual(
            {wr: self.world.names(wr) for wr in ALL_WRS}, before)

    def test_reset_with_incremental_on_checks_every_file_first(self) -> None:
        # Graphify, PR #468: WR_C did not change, so an incremental group
        # list would leave it out of the notes-token check and the purge
        # would delete a file the run then holds. A reset reads in full.
        from pipeline import orchestrate as orch

        self._baseline()
        self.world.add_row(SHEET_A, WR_A)
        purge = mock.MagicMock()

        def held(groups: Any) -> set[str]:
            return {WR_C} & {
                orch.derive_group_wr(rows) for rows in groups.values()}

        run = self.run_once(
            incremental=True, RESET_WR_LIST={WR_A, WR_C},
            _notes_token_held_wrs=held, purge_existing_hashed_outputs=purge)
        self.assertIn("trigger5_operator_flag", run.text)
        self.assertEqual(
            [c.args[2] for c in purge.call_args_list], [{WR_A}])

    def test_edit_between_two_partial_tries_holds_every_file(self) -> None:
        # Graphify, PR #468: the first try keeps two rows, then the sheet
        # is edited and the second try keeps one newer row. Whichever is
        # used, no file may be built from it.
        self._baseline()
        self._change_all()
        before = {wr: self.world.names(wr) for wr in ALL_WRS}
        self.world.add_row(SHEET_B, WR_B)
        rows = self.world.sheets[SHEET_B]
        good = [row["Units Total Price"] for row in rows]
        rows[2]["Units Total Price"] = "bad"
        real = fetch.parse_price

        def parse(value: Any) -> float:
            if value == "bad":
                rows[0]["Units Total Price"] = "$999.00"
                rows[1]["Units Total Price"] = "bad"
                self.world.live_version[SHEET_B] += 1
                raise ValueError("bad row")
            return real(value)

        for incremental in (False, True):
            with self.subTest(incremental=incremental), mock.patch.object(
                fetch, "parse_price", parse,
            ):
                run = self.run_once(incremental=incremental)
                self.assertEqual(run.uploaded, [])
                self.assertEqual(run.built, [])
                self.assertEqual(
                    {wr: self.world.names(wr) for wr in ALL_WRS}, before)
        rows[1]["Units Total Price"], rows[2]["Units Total Price"] = good[1:]
        self.world.live_version[SHEET_B] += 1
        after = self.run_once()
        self.assertEqual(after.uploaded, ALL_WRS)
        self.assertEqual(after.row_counts[WR_B], 2)

    def test_missing_attachment_is_not_rebuilt_from_part_of_the_rows(
        self,
    ) -> None:
        self._baseline()
        self.world.attachments[int(WR_SHARED)] = []
        self.world.broken.add(SHEET_B)
        self.assertEqual(self.run_once().uploaded, [])
        self.world.broken.clear()
        self.assertEqual(self.run_once().uploaded, [WR_SHARED])

    def test_unchanged_file_with_no_attachment_is_not_rebuilt(self) -> None:
        # Which files the sheet feeds is unknown, so even a file whose
        # rows look unchanged may not be built again.
        self._baseline()
        self.world.attachments[int(WR_C)] = []
        self.world.row_state.pop(SHEET_B)
        self.world.broken.add(SHEET_B)
        run = self.run_once()
        self.assertEqual(run.built, [])
        self.assertIn(f"Work request {WR_C} week 072626", run.text)
        self.world.broken.clear()
        self.assertEqual(self.run_once().uploaded, [WR_C])

    def test_partly_read_sheet_holds_its_files(self) -> None:
        # The sheet answers, but processing stops after its first row.
        self._baseline()
        self._change_all()
        self.world.sheets[SHEET_B][1]["Units Total Price"] = "bad"
        real = fetch.parse_price

        def parse(value: Any) -> float:
            if value == "bad":
                raise ValueError("bad row")
            return real(value)

        with mock.patch.object(fetch, "parse_price", parse):
            run = self.run_once()
        self.assertEqual(run.uploaded, [WR_A, WR_C])

    def test_partly_read_last_run_does_not_count_as_a_record(self) -> None:
        # Greptile, PR #468: the first run stops inside sheet B, before
        # its WR_SHARED row, yet ends green with its writes confirmed.
        self.world.sheets[SHEET_B][1]["Units Total Price"] = "bad"
        real = fetch.parse_price

        def parse(value: Any) -> float:
            if value == "bad":
                raise ValueError("bad row")
            return real(value)

        with mock.patch.object(fetch, "parse_price", parse):
            self.run_once()
        self.assertNotIn(WR_SHARED, self.world.row_state[SHEET_B])
        self.assertTrue(self.world.ledger[0]["notes"]["mem_confirmed"])
        self._change_all()
        self.world.broken.add(SHEET_B)
        self._assert_everything_held()

    def test_run_from_before_this_record_holds_every_changed_file(
        self,
    ) -> None:
        self._baseline()
        self._change_all()
        del self.world.ledger[0]["notes"][fsh.COMPLETE_READS_KEY]
        self.world.broken.add(SHEET_B)
        self._assert_everything_held()

    def test_changed_rules_hold_every_changed_file(self) -> None:
        # Greptile, PR #468: a row can become billable without an edit.
        self._baseline()
        self._change_all()
        self.world.broken.add(SHEET_B)
        flipped = not gwp.RATE_RECALC_SKIP_ORIGINAL_CONTRACT
        with mock.patch.object(
            gwp, "RATE_RECALC_SKIP_ORIGINAL_CONTRACT", flipped,
        ):
            run = self._assert_everything_held()
        self.assertIn("rates, settings or code changed", run.text)

    def test_edit_after_discovery_holds_every_changed_file(self) -> None:
        self._baseline()
        self._change_all()
        self.world.broken.add(SHEET_B)
        self.world.after_discovery = (
            lambda: self.world.add_row(SHEET_B, WR_C))
        self._assert_everything_held()

    def test_unknown_live_version_holds_every_changed_file(self) -> None:
        self._baseline()
        self._change_all()
        self.world.broken.add(SHEET_B)
        self.world.no_version.add(SHEET_B)
        self._assert_everything_held()

    def test_limited_run_neither_loses_nor_invents_a_record(self) -> None:
        self._baseline()
        self.world.limited_to = {SHEET_A, SHEET_C}
        self.run_once()
        self.world.limited_to = None
        self._change_all()
        self.world.broken.add(SHEET_B)
        self.assertEqual(self.run_once().uploaded, [WR_A, WR_C])

        # B is read again but its rows are not saved; the limited run
        # after it confirms only its own sheets.
        self.world.broken.clear()
        self.world.add_row(SHEET_B, WR_C)
        self.world.unsaved.add(SHEET_B)
        self.run_once()
        self.world.limited_to = {SHEET_A, SHEET_C}
        self.run_once()
        self.assertTrue(self.world.ledger[0]["notes"]["mem_confirmed"])
        self.world.limited_to = None
        self._change_all()
        self.world.broken.add(SHEET_B)
        self._assert_everything_held()

    def test_failed_read_does_not_move_the_saved_read_times(self) -> None:
        self._baseline()
        before = {s: r["read_at"] for s, r in self.world.registry.items()}
        self.world.broken.add(SHEET_B)
        self.run_once()
        after = {s: r["read_at"] for s, r in self.world.registry.items()}
        self.assertEqual(after[SHEET_B], before[SHEET_B])
        self.assertGreater(after[SHEET_A], before[SHEET_A])

    def test_run_without_any_row_reports_the_sheets_and_stops(self) -> None:
        self._baseline()
        before = {wr: self.world.names(wr) for wr in ALL_WRS}
        self._change_all()
        self.world.broken.update(self.world.sheets)
        run = self.run_once()
        self.assertEqual(run.exit_code, 1)
        self.assertIn("No valid data rows found", run.text)
        self.assertIn("3 source sheet(s) failed every read", run.text)
        self.assertIn("::warning title=Billing files held", run.stdout)
        self.assertEqual(run.alerts, 1)
        self.assertEqual(run.checkin, MonitorStatus.ERROR)
        self.assertEqual(self.world.ledger[0]["status"], "failed")
        self.assertEqual(
            {wr: self.world.names(wr) for wr in ALL_WRS}, before)

    def test_incremental_run_without_any_row_is_not_a_no_change_run(
        self,
    ) -> None:
        for failed in ({SHEET_B}, {SHEET_A, SHEET_B, SHEET_C}):
            with self.subTest(failed=sorted(failed)):
                self.world = World()
                self._baseline()
                before = {wr: self.world.names(wr) for wr in ALL_WRS}
                for sheet in failed:  # no saved version: read in full
                    self.world.registry[sheet]["last_sheet_version"] = None
                self.world.broken |= failed
                run = self.run_once(incremental=True)
                self.assertIn("PHASE 2a/2b complete", run.text)
                self.assertEqual(run.exit_code, 1)
                self.assertIn("No valid data rows found", run.text)
                self.assertIn(
                    f"{len(failed)} source sheet(s) failed every read",
                    run.text)
                self.assertIn(
                    "::warning title=Billing files held", run.stdout)
                self.assertEqual(run.checkin, MonitorStatus.ERROR)
                self.assertEqual(self.world.ledger[0]["status"], "failed")
                self.assertEqual(
                    {wr: self.world.names(wr) for wr in ALL_WRS}, before)

    def test_incremental_run_with_no_change_still_ends_green(self) -> None:
        self._baseline()
        run = self.run_once(incremental=True)
        self.assertIn("PHASE 2a/2b complete: 0 delta row(s)", run.text)
        self.assertEqual(run.exit_code, 0)
        self.assertEqual(run.uploaded, [])
        self.assertNotIn("No valid data rows found", run.text)
        self.assertEqual(run.checkin, MonitorStatus.OK)

    def test_incremental_partial_read_holds_every_file_of_the_sheet(
        self,
    ) -> None:
        # The partial rows are saved before the hold is decided. They cover
        # WR_B only; the rows on file must still hold WR_SHARED too.
        self._baseline()
        before = {wr: self.world.names(wr) for wr in (WR_B, WR_SHARED)}
        self._change_all()
        self.world.registry[SHEET_B]["last_sheet_version"] = None
        price = self.world.sheets[SHEET_B][1]["Units Total Price"]
        real, saved = fetch.parse_price, []

        def parse(value: Any) -> float:
            if value == price:
                raise ValueError("bad row")
            return real(value)

        def record(sheet: int, _run: str, bucket: list) -> dict[str, Any]:
            if sheet == SHEET_B:
                saved.append({r["Work Request #"] for r in bucket})
            return write(sheet, _run, bucket)

        writer = self.world.memory_writer()
        write = writer.upsert_rows_bulk_result.side_effect
        writer.upsert_rows_bulk_result.side_effect = record
        with mock.patch.object(fetch, "parse_price", parse):
            run = self.run_once(incremental=True, _mem_writer=writer)
        self.assertIn("PHASE 2a/2b complete", run.text)
        self.assertEqual(saved, [{WR_B}])
        self.assertEqual(run.uploaded, [WR_A, WR_C])
        self.assertEqual(
            {wr: self.world.names(wr) for wr in before}, before)
        self.assertEqual(run.checkin, MonitorStatus.ERROR)
        recovered = self.run_once(incremental=True)
        self.assertEqual(recovered.uploaded, [WR_SHARED])

    def test_saving_rows_never_removes_a_recorded_row(self) -> None:
        # Why a partial save cannot narrow the hold (and what the fake
        # "row_state" above copies).
        sql = (Path(__file__).parents[1] / "pipeline_memory"
               / "schema.sql").read_text(encoding="utf-8")
        body = sql.split(
            "CREATE OR REPLACE FUNCTION pipeline_memory.upsert_rows_bulk("
        )[1].split("$$;")[0]
        body = re.sub(r"--[^\n]*", "", body)
        self.assertIn("ON CONFLICT (sheet_id, row_id) DO UPDATE", body)
        self.assertNotRegex(body, r"(?i)\b(DELETE|TRUNCATE)\b")


class FetchSecondTryTests(unittest.TestCase):
    """``get_all_source_rows`` against the in-memory Smartsheet."""

    def setUp(self) -> None:
        self.world = World()
        patcher = mock.patch.object(gwp, "RATE_CUTOFF_DATE", None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self) -> list[dict[str, Any]]:
        sources = [
            {"id": s, "name": f"Sheet {s}", "column_mapping": dict(COLUMNS)}
            for s in self.world.sheets
        ]
        return fetch.get_all_source_rows(self.world.client(), sources)

    def test_recovered_sheet_is_complete_and_not_an_error(self) -> None:
        self.world.fail_next[SHEET_B] = 1
        with mock.patch.object(
            fetch, "sentry_capture_with_context",
        ) as capture:
            rows = self.fetch()
        self.assertEqual(len(rows), 5)
        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())
        self.assertIn(SHEET_B, fetch.get_last_sheet_versions())
        capture.assert_not_called()

    def test_partial_first_try_is_replaced_not_added(self) -> None:
        self.world.sheets[SHEET_B][1]["Units Total Price"] = "bad"
        real, seen = fetch.parse_price, []

        def parse(value: Any) -> float:
            if value == "bad":
                seen.append(value)
                if len(seen) == 1:
                    raise ValueError("bad row")
                return 60.0
            return real(value)

        with mock.patch.object(fetch, "parse_price", parse):
            rows = self.fetch()
        ids = [r["__row_id"] for r in rows]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 5)
        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())

    def test_failed_twice_is_reported_once_without_a_version(self) -> None:
        self.world.broken.add(SHEET_B)
        with mock.patch.object(
            fetch, "sentry_capture_with_context",
        ) as capture:
            rows = self.fetch()
        self.assertEqual({r["__source_sheet_id"] for r in rows},
                         {SHEET_A, SHEET_C})
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {SHEET_B})
        self.assertNotIn(SHEET_B, fetch.get_last_sheet_versions())
        capture.assert_called_once()

    def test_a_later_call_can_keep_the_earlier_failures(self) -> None:
        self.world.broken.add(SHEET_B)
        self.fetch()
        failed = fetch.get_last_full_read_failed_sheet_ids()
        self.world.broken.clear()
        self.fetch()
        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())
        fetch.keep_full_read_failures(failed)
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {SHEET_B})
        self.assertNotIn(SHEET_B, fetch.get_last_sheet_versions())
        self.assertIn(SHEET_A, fetch.get_last_sheet_versions())

    def test_rate_tables_are_fingerprinted_before_any_row(self) -> None:
        self.fetch()
        first = fetch.get_last_rate_tables_fingerprint()
        self.assertTrue(first)
        self.fetch()
        self.assertEqual(fetch.get_last_rate_tables_fingerprint(), first)
        with mock.patch.object(
            fetch, "load_contract_rates", return_value={"ZZ-1": 1},
        ):
            self.fetch()
        second = fetch.get_last_rate_tables_fingerprint()
        versions = ({"ZZ-1": "G"}, {"G": {"install": 1}}, {}, "fp")
        with mock.patch.object(
            gwp, "RATE_CUTOFF_DATE", datetime.date(2031, 1, 1),
        ), mock.patch.object(
            fetch, "load_rate_versions", return_value=versions,
        ), mock.patch.object(fetch, "_RATES_FINGERPRINT", ""):
            self.fetch()
        third = fetch.get_last_rate_tables_fingerprint()
        self.assertEqual(len({first, second, third}), 3)

    def test_over_limit_sheet_stops_the_run_whatever_fails_second(
        self,
    ) -> None:
        class OverLimit(Exception):
            pass

        real, tries = self.world.get_sheet, []

        def get_sheet(sheet_id: int, **kw: Any) -> NS:
            if sheet_id == SHEET_B:
                tries.append(kw)
                # First try: unpaged read, then the paged fallback.
                raise (OverLimit() if len(tries) == 1
                       else RuntimeError("other failure"))
            return real(sheet_id, **kw)

        with mock.patch.object(
            self.world, "get_sheet", get_sheet,
        ), mock.patch.object(
            fetch, "is_cell_limit_error",
            side_effect=lambda exc: isinstance(exc, OverLimit),
        ), self.assertRaisesRegex(RuntimeError, str(SHEET_B)):
            self.fetch()
        self.assertEqual(len(tries), 3)


class DiscoverySecondTryTests(unittest.TestCase):
    SHEET = 5551111

    def discover(self, failures: int) -> tuple[Any, mock.MagicMock]:
        good = NS(name="S", version=1, rows=[], columns=[
            NS(id=55, title="Weekly Reference Logged Date", type="DATE"),
            NS(id=56, title="Work Request #", type="TEXT_NUMBER"),
        ])
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = (
            [RuntimeError("temporary failure")] * failures + [good] * 3)
        client.Sheets.list_sheets.return_value = NS(data=[])
        env = {
            "LIMITED_SHEET_IDS": str(self.SHEET),
            "SUBCONTRACTOR_FOLDER_IDS": "", "ORIGINAL_CONTRACT_FOLDER_IDS": "",
        }
        with mock.patch.dict("os.environ", env), mock.patch.object(
            gwp, "SUBCONTRACTOR_FOLDER_IDS", [],
        ), mock.patch.object(
            gwp, "ORIGINAL_CONTRACT_FOLDER_IDS", [],
        ), mock.patch.object(
            discovery, "sentry_capture_sheet_drop",
        ) as capture:
            try:
                return discovery.discover_source_sheets(client), capture
            except RuntimeError as exc:
                return exc, capture

    def test_second_try_keeps_the_sheet(self) -> None:
        result, capture = self.discover(1)
        self.assertEqual([s["id"] for s in result], [self.SHEET])
        capture.assert_not_called()

    def test_failing_twice_still_stops_the_run(self) -> None:
        result, capture = self.discover(2)
        self.assertIsInstance(result, RuntimeError)
        self.assertIn(str(self.SHEET), str(result))
        capture.assert_called_once()


class ResolveScopeTests(unittest.TestCase):
    LEDGER = [{"started_at": "t", "status": "success", "notes": {
        fsh.COMPLETE_READS_KEY: {
            "rules": "r1", "versions": {"1": 5, "2": 6}}}}]

    def resolve(self, failed: set[int], **kw: Any) -> fsh.HoldScope:
        args: dict[str, Any] = {
            "ledger_rows": self.LEDGER, "rules": "r1",
            "rows": [], "correction_pairs": lambda: set(),
            "read_live_version": {1: 5, 2: 6}.get,
            "read_recorded_wrs": {1: {"11"}, 2: {"22"}}.get,
        }
        args.update(kw)
        return fsh.resolve_hold_scope(failed, **args)

    def test_no_failure_reads_nothing(self) -> None:
        boom = mock.Mock(side_effect=AssertionError)
        scope = self.resolve(
            set(), read_recorded_wrs=boom, correction_pairs=boom,
            read_live_version=boom)
        self.assertIs(scope, fsh.NO_HOLD)
        self.assertFalse(scope.active or scope.holds("11"))

    def test_partial_rows_and_corrections_are_added(self) -> None:
        scope = self.resolve(
            {1}, rows=[
                {"__source_sheet_id": 1, "Work Request #": 33.0},
                {"__source_sheet_id": 2, "Work Request #": "44"},
            ], correction_pairs=lambda: {("55", "072626")})
        self.assertEqual(scope.mode, fsh.MODE_WRS)
        self.assertEqual(scope.wrs, {"11", "33", "55"})

    def test_anything_unproven_holds_everything(self) -> None:
        def boom(*_a: Any) -> Any:
            raise RuntimeError("down")

        def ledger(**notes: Any) -> list[dict[str, Any]]:
            return [{**self.LEDGER[0], "notes": notes}, *self.LEDGER]

        key = fsh.COMPLETE_READS_KEY
        cases: dict[str, dict[str, Any]] = {
            "one of two changed": {"read_live_version": {1: 5, 2: 7}.get},
            "one version unknown": {"read_live_version": {1: 5}.get},
            "version check raises": {"read_live_version": boom},
            "one not recorded": {"ledger_rows": ledger(
                **{key: {"rules": "r1", "versions": {"1": 5}}})},
            "other rules": {"rules": "r2"},
            "rules unknown": {"rules": "", "ledger_rows": ledger(
                **{key: {"rules": "", "versions": {"1": 5, "2": 6}}})},
            "writes confirmed, reads not": {
                "ledger_rows": ledger(mem_confirmed=True)},
            "no ledger": {"ledger_rows": None},
            "empty ledger": {"ledger_rows": []},
            "last run failed": {"ledger_rows": [
                {**self.LEDGER[0], "status": "failed"}, *self.LEDGER]},
            "nothing recorded": {"read_recorded_wrs": lambda _s: set()},
            "unreadable": {"read_recorded_wrs": lambda _s: None},
            "reader raises": {"read_recorded_wrs": boom},
            "corrections raise": {"correction_pairs": boom},
        }
        for name, kw in cases.items():
            with self.subTest(name):
                scope = self.resolve({1, 2}, **kw)
                self.assertTrue(scope.holds_everything)
                self.assertTrue(scope.holds("any"))
                self.assertTrue(scope.reason)

    def test_smartsheet_outage_is_asked_once(self) -> None:
        read = mock.Mock(return_value=None)
        self.resolve({1, 2}, read_live_version=read)
        read.assert_called_once()

    def test_only_proven_sheets_keep_their_saved_version(self) -> None:
        scope = self.resolve({1, 2}, read_live_version={1: 5, 2: 7}.get)
        self.assertEqual(
            fsh.registry_versions(scope, {3: 9}), {1: 5, 3: 9})

    def test_failed_sheets_keep_their_saved_read_time(self) -> None:
        scope = self.resolve({1, 2, 3})
        times = fsh.registry_read_times(
            scope, {1: "now", 2: "now", 3: "now", 4: "now"},
            {1: {"last_read_at": "t2", "last_full_read_at": "t1"},
             2: {"last_read_at": "t2", "last_full_read_at": None}})
        self.assertEqual(times, {1: "t1", 2: "t2", 3: None, 4: "now"})

    def test_same_wr_token_as_the_writer_and_the_file_names(self) -> None:
        for raw in (90101.0, "90101", "WR 9/1", "é-9_1", "x" * 60, None, ""):
            with self.subTest(raw):
                self.assertEqual(
                    fsh.sanitized_wr(raw),
                    mem_writer._sanitized_wr({"Work Request #": raw}))
                if raw:
                    self.assertEqual(
                        fsh.sanitized_wr(raw),
                        config._RE_SANITIZE_HELPER_NAME.sub(
                            "_", str(raw).split(".")[0])[:50])


class RulesFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(fetch, "_LAST_RATE_TABLES_FP", "rates")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stable_and_sensitive_to_each_input(self) -> None:
        base = fsh.rules_fingerprint()
        self.assertTrue(base)
        self.assertEqual(fsh.rules_fingerprint(), base)
        with tempfile.TemporaryDirectory() as tmp:
            code = Path(tmp) / "repo"
            for name in ("pipeline", "pipeline_memory"):
                (code / name).mkdir(parents=True)
            (code / "generate_weekly_pdfs.py").write_text("x = 1\n")
            changes = [
                (gwp, "RATE_CUTOFF_DATE", "2031-01-01"),
                (pricing, "RATE_RECALC_WEEKLY_FALLBACK",
                 not pricing.RATE_RECALC_WEEKLY_FALLBACK),
                (gwp, "SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED",
                 not gwp.SUBCONTRACTOR_RATE_RECALC_PREACCEPTANCE_ENABLED),
                (gwp, "SUBCONTRACTOR_SHEET_IDS", {SHEET_B}),
                (gwp, "_FOLDER_DISCOVERED_SUB_IDS", {SHEET_B}),
                (gwp, "_FOLDER_DISCOVERED_ORIG_IDS", {SHEET_B}),
                (fetch, "_LAST_RATE_TABLES_FP", "other rates"),
                (fsh, "_REPO_ROOT", code),
            ]
            for module, name, value in changes:
                with self.subTest(name), mock.patch.object(
                    module, name, value,
                ):
                    self.assertNotEqual(fsh.rules_fingerprint(), base)

    def test_failure_is_empty_not_an_error(self) -> None:
        with mock.patch.object(fsh, "_REPO_ROOT", Path("/nonexistent")):
            self.assertEqual(fsh.rules_fingerprint(), "")
        with mock.patch.object(fetch, "_LAST_RATE_TABLES_FP", ""):
            self.assertEqual(fsh.rules_fingerprint(), "")


class SentryAlertTests(unittest.TestCase):
    def test_alert_carries_no_source_rows(self) -> None:
        # Greptile, PR #468: Foreman Notes mapping is off, so only the
        # event's own tag can remove the caller's local variables.
        events: list[Any] = []
        client = _sentry_client(events)
        scope = fsh.HoldScope(fsh.MODE_ALL, frozenset({SHEET_B}))

        def caller() -> None:
            all_rows = [{"Foreman": "Private Person"}]
            fsh.report_run_end(
                scope, [(WR_B, "072626", "primary")], github_actions=False)
            fsh.report_no_rows({SHEET_B}, github_actions=False)
            self.assertTrue(all_rows)

        with mock.patch.object(
            fn, "mapping_enabled", return_value=False,
        ), mock.patch.object(
            observability, "SENTRY_DSN", "https://key@example.invalid/1",
        ), sentry_sdk.isolation_scope() as iso:
            iso.set_client(client)
            # What a real run has already attached by the time this fires.
            sentry_sdk.set_context(
                "audit_results", {"rows": [{"work_request": WR_A}]})
            sentry_sdk.set_context("configuration", {"max_groups": 0})
            sentry_sdk.add_breadcrumb(
                category="httpx",
                message=f"GET /group_content_hash?wr=eq.{WR_A}"
                        "&identifier=eq.Private_Person")
            caller()
        self.assertEqual(len(events), 2)
        sent = repr(events)
        self.assertIn(str(SHEET_B), sent)
        self.assertIn("1 billing file(s) held", sent)
        self.assertIn("'function': 'caller'", sent)
        self.assertNotIn("Private Person", sent)
        self.assertNotIn("Private_Person", sent)
        self.assertNotIn(WR_A, sent)
        self.assertIn("max_groups", sent)


class RecordedWrReaderTests(unittest.TestCase):
    def _read(self, pages: list[Any]) -> tuple[Any, mock.MagicMock]:
        client = mock.MagicMock()
        table = client.schema.return_value.table.return_value
        query = table.select.return_value.eq.return_value.order.return_value
        with mock.patch.object(
            mem_reader, "get_client", return_value=client,
        ), mock.patch.object(
            mem_reader, "with_retry", side_effect=lambda fn, op: (
                fn(), pages.pop(0))[1],
        ), mock.patch.object(mem_reader, "_ROW_STATE_PAGE_SIZE", 2):
            return mem_reader.get_row_state_wrs(1), query

    def test_reads_every_page(self) -> None:
        wrs, query = self._read([
            NS(data=[{"wr": "1"}, {"wr": "2"}]), NS(data=[{"wr": "3"}])])
        self.assertEqual(wrs, {"1", "2", "3"})
        self.assertEqual(
            [c.args for c in query.range.call_args_list], [(0, 1), (2, 3)])

    def test_failed_page_is_unknown_not_partial(self) -> None:
        for bad in (None, NS(data=None)):
            wrs, _ = self._read([NS(data=[{"wr": "1"}, {"wr": "2"}]), bad])
            self.assertIsNone(wrs)

    def test_no_client_is_unknown(self) -> None:
        with mock.patch.object(mem_reader, "get_client", return_value=None):
            self.assertIsNone(mem_reader.get_row_state_wrs(1))


class CleanupHeldWrTests(unittest.TestCase):
    def test_held_wr_loses_nothing_others_are_cleaned(self) -> None:
        def pair(wr: str) -> list[NS]:
            return [
                NS(id=int(wr) * 10 + n,
                   name=f"WR_{wr}_WeekEnding_072626_{t}_{h}.xlsx",
                   created_at=None)
                for n, (t, h) in enumerate(
                    (("120000", "a" * 16), ("130000", "b" * 16)))
            ]

        rows = {1: pair(WR_A), 2: pair(WR_B)}
        client = mock.MagicMock()
        client.Attachments.list_row_attachments.side_effect = (
            lambda _s, row: NS(data=rows[row]))
        cleanup_untracked_sheet_attachments(
            client, TARGET, {(WR_A, "072626", "primary", "")}, False,
            target_sheet=NS(rows=[NS(id=1), NS(id=2)]),
            held_wrs=frozenset({WR_B}))
        deleted = [c.args[1] for c in
                   client.Attachments.delete_attachment.call_args_list]
        self.assertEqual(deleted, [int(WR_A) * 10])


class CleanupKeepsNewestUploadTests(unittest.TestCase):
    """Two copies of one billing file share a name; upload time decides.

    When the saved attachment record is out of date (its write failed) or
    the old file could not be deleted, the new upload lands beside the old
    one. Cleanup must remove the OLD copy, however Smartsheet lists them.
    """

    NAME = f"WR_{WR_A}_WeekEnding_072626_User_Pat.xlsx"
    OLD = datetime.datetime(2026, 7, 26, 9, tzinfo=datetime.timezone.utc)
    NEW = datetime.datetime(2026, 7, 26, 11, tzinfo=datetime.timezone.utc)

    def _deleted(self, *atts: NS) -> list[int]:
        client = mock.MagicMock()
        client.Attachments.list_row_attachments.return_value = NS(
            data=list(atts))
        cleanup_untracked_sheet_attachments(
            client, TARGET, {(WR_A, "072626", "primary", "Pat")}, False,
            target_sheet=NS(rows=[NS(id=1)]))
        return [c.args[1] for c in
                client.Attachments.delete_attachment.call_args_list]

    def test_same_name_keeps_newest_in_either_listing_order(self) -> None:
        old = NS(id=1, name=self.NAME, created_at=self.OLD)
        new = NS(id=2, name=self.NAME, created_at=self.NEW)
        self.assertEqual(self._deleted(old, new), [1])
        self.assertEqual(self._deleted(new, old), [1])

    def test_old_file_with_time_in_its_name_loses_to_new_clean_name(
        self,
    ) -> None:
        old = NS(id=1, created_at=self.OLD, name=(
            f"WR_{WR_A}_WeekEnding_072626_235959_User_Pat_{'a' * 16}.xlsx"))
        new = NS(id=2, name=self.NAME, created_at=self.NEW)
        self.assertEqual(self._deleted(old, new), [1])

    def test_unknown_age_deletes_nothing(self) -> None:
        self.assertEqual(self._deleted(
            NS(id=1, name=self.NAME, created_at=None),
            NS(id=2, name=self.NAME, created_at=self.NEW)), [])

    def test_real_sdk_attachments_carry_the_upload_time(self) -> None:
        from smartsheet.models import Attachment
        old, new = (
            Attachment({"id": i, "name": self.NAME, "createdAt": at})
            for i, at in ((1, "2026-07-26T09:00:00Z"),
                          (2, "2026-07-26T11:00:00Z")))
        self.assertEqual(self._deleted(old, new), [1])


if __name__ == "__main__":
    unittest.main()
