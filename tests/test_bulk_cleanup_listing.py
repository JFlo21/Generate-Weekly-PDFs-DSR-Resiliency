"""Attachment cleanup reads one bulk listing per sheet, not one per row.

The end-of-run cleanup made one ``list_row_attachments`` call for every
target-sheet row on every run, and the reset purge did the same. Both now
use the sheet-level listing and fall back to the per-row lookup when it
fails. Offline: fake clients, fictional WR numbers only.
"""
from __future__ import annotations

import ast
import datetime
import itertools
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

from smartsheet.exceptions import RateLimitExceededError

_TESTS = Path(__file__).resolve().parent
for _p in (str(_TESTS.parent), str(_TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import generate_weekly_pdfs as gwp  # noqa: E402
import test_smartsheet_retry as retry_tests  # noqa: E402
import test_upload_time_reserve as reserve_tests  # noqa: E402
from pipeline import cleanup  # noqa: E402

SHEET = 555
NAME_A = "WR_90101_WeekEnding_122726_User_Test_Person.xlsx"
NAME_B = "WR_90102_WeekEnding_122726_User_Test_Person.xlsx"


def _att(att_id: int, row_id: int, name: str = NAME_A, day: int = 1) -> NS:
    return NS(
        id=att_id, name=name, parent_id=row_id, parent_type="ROW",
        created_at=datetime.datetime(
            2026, 12, day, tzinfo=datetime.timezone.utc),
    )


class _Client:
    """Sheet with attachments; records listing calls and deletions."""

    def __init__(self, atts: list, rows: list, bulk_fails: bool = False):
        self.atts, self.bulk_fails = atts, bulk_fails
        self.bulk_calls, self.row_calls = 0, []
        self.deleted: list[int] = []
        self.sheet = NS(rows=[NS(id=r) for r in rows])
        self.Sheets = NS(get_sheet=lambda sid: self.sheet)
        self.Attachments = NS(
            list_all_attachments=self._bulk,
            list_row_attachments=self._row,
            delete_attachment=lambda sid, aid: self.deleted.append(aid),
        )

    def _bulk(self, sheet_id: Any, page_size: Any = None,
              include_all: Any = None) -> NS:
        if self.bulk_fails:
            raise ValueError("bulk listing down")
        self.bulk_calls += 1
        data = self.atts if include_all else self.atts[:1]
        return NS(total_count=len(self.atts), data=data)

    def _row(self, sheet_id: Any, row_id: Any) -> NS:
        self.row_calls.append(row_id)
        return NS(data=[a for a in self.atts if a.parent_id == row_id])


class PurgeBulkListingTests(unittest.TestCase):
    def _purge(self, client: _Client, subset: set | None = None) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gwp, "OUTPUT_FOLDER", tmp):
            cleanup.purge_existing_hashed_outputs(client, SHEET, subset, False)

    def _atts(self) -> list:
        return [_att(1, 10), _att(2, 11, NAME_B), _att(3, 11, "notes.pdf")]

    def test_purge_makes_no_per_row_calls(self) -> None:
        client = _Client(self._atts(), rows=[10, 11, 12])
        self._purge(client)
        self.assertEqual(sorted(client.deleted), [1, 2])
        self.assertEqual(client.row_calls, [])
        self.assertEqual(client.bulk_calls, 2)  # count probe + listing

    def test_purge_subset_still_scopes_deletes(self) -> None:
        client = _Client(self._atts(), rows=[10, 11])
        self._purge(client, {"90102"})
        self.assertEqual(client.deleted, [2])

    def test_purge_falls_back_to_per_row(self) -> None:
        client = _Client(self._atts(), rows=[10, 11, 12], bulk_fails=True)
        self._purge(client)
        self.assertEqual(sorted(client.deleted), [1, 2])
        self.assertEqual(client.row_calls, [10, 11, 12])

    def test_rate_limited_sheet_is_skipped_and_the_next_purged(
        self,
    ) -> None:
        for call in ("probe", "listing"):
            with self.subTest(call=call):
                limited = _Client(self._atts(), rows=[10, 11, 12])
                bulk = limited._bulk

                def limit(sheet_id: Any, page_size: Any = None,
                          include_all: Any = None) -> NS:
                    if call == ("listing" if include_all else "probe"):
                        raise RateLimitExceededError(
                            None, "4003: rate limited")
                    return bulk(sheet_id, page_size, include_all)

                limited.Attachments.list_all_attachments = limit
                other = _Client(self._atts(), rows=[10, 11, 12])
                with self.assertLogs(level="WARNING") as cm:
                    self._purge(limited)
                    self._purge(other)
                self.assertEqual(limited.deleted, [])
                self.assertEqual(limited.row_calls, [])
                self.assertEqual(sorted(other.deleted), [1, 2])
                (message,) = [
                    r.getMessage() for r in cm.records
                    if "Remote hash reset skipped" in r.getMessage()]
                self.assertIn(str(SHEET), message)
                self.assertIn("matching no current group", message)


class ImportDirectionTests(unittest.TestCase):
    def test_cleanup_and_listing_never_import_orchestrate(self) -> None:
        """``orchestrate`` imports both, so an import back, even inside a
        function, is a loop."""
        for module in ("cleanup", "attachment_listing"):
            path = Path(cleanup.__file__).with_name(f"{module}.py")
            imported: set[str] = set()
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imported.add(node.module or "")
                    imported.update(
                        f"{node.module}.{alias.name}" for alias in node.names
                    )
            with self.subTest(module=module):
                self.assertNotIn("pipeline.orchestrate", imported)


class NewestDuplicateTests(unittest.TestCase):
    def test_newest_upload_is_kept_in_any_listing_order(self) -> None:
        atts = [_att(1, 10, day=1), _att(2, 10, day=3), _att(3, 10, day=2)]
        ident = cleanup.build_group_identity(NAME_A)
        for order in itertools.permutations(atts):
            with self.subTest(order=[a.id for a in order]):
                client = _Client(list(order), rows=[10])
                gwp.cleanup_untracked_sheet_attachments(
                    client, SHEET, {ident}, False,
                    attachment_cache={10: list(order)},
                    target_sheet=client.sheet,
                )
                self.assertEqual(sorted(client.deleted), [1, 3])


class MainCleanupWiringTests(reserve_tests._MainDriver):
    def _run(self, bulk_fails: bool, **extra: Any) -> _Client:
        from pipeline import orchestrate as orch

        # Two same-named files on row 1: cleanup must delete the older one.
        fake = _Client(
            [_att(1, 1, day=1), _att(2, 1, day=2)], rows=[1, 2],
            bulk_fails=bulk_fails)
        client = mock.MagicMock()
        client.Attachments.list_all_attachments.side_effect = fake._bulk
        client.Attachments.list_row_attachments.side_effect = fake._row
        client.Attachments.delete_attachment.side_effect = (
            fake.Attachments.delete_attachment)
        self._drive(rate=0.0, base=0.0, extra=tuple(
            (orch, name, value) for name, value in extra.items()
        ), fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (orch, "create_target_sheet_map_with_quarantine",
             {"return_value": ({}, fake.sheet, frozenset())}),
            (orch, "create_target_sheet_map_for",
             {"return_value": ({}, None)}),
        ))
        return fake

    def test_cleanup_uses_the_bulk_listing(self) -> None:
        fake = self._run(bulk_fails=False)
        self.assertEqual(fake.deleted, [1])
        self.assertEqual(fake.row_calls, [])

    def test_cleanup_falls_back_to_per_row(self) -> None:
        fake = self._run(bulk_fails=True)
        self.assertEqual(fake.deleted, [1])
        self.assertEqual(fake.row_calls, [1, 2])

    def test_dry_run_lists_and_deletes_nothing(self) -> None:
        fake = self._run(bulk_fails=False, SKIP_UPLOAD=True)
        self.assertEqual(fake.deleted, [])
        self.assertEqual(fake.bulk_calls, 0)


class PerSheetCleanupCacheTests(reserve_tests._MainDriver):
    """TARGET and PPP cleanup never read each other's attachments.

    Row 1 exists on BOTH sheets and holds two same-named files on each, so
    each pass must delete its own older file and nothing else. The cache
    decides which billing attachments are deleted.
    """

    TARGET, PPP = 700001, 700002
    PPP_NAME = "WR_90101_WeekEnding_122726_ReducedSub_User_Test_Person.xlsx"

    def _run(
        self, failing: frozenset[int] = frozenset(),
        limited: dict[int, str] | None = None,
    ) -> NS:
        """``limited`` maps a sheet to its rate-limited call: "probe" or
        "listing"."""
        from pipeline import orchestrate as orch

        atts = {
            self.TARGET: [_att(1, 1, day=1), _att(2, 1, day=2)],
            self.PPP: [
                _att(11, 1, self.PPP_NAME, day=1),
                _att(12, 1, self.PPP_NAME, day=2),
            ],
        }
        rows = {self.TARGET: [1, 2], self.PPP: [1, 3]}
        sheets = {
            sid: NS(rows=[NS(id=r) for r in ids])
            for sid, ids in rows.items()
        }
        log = NS(bulk=[], row=[], deleted=[])

        def bulk(sheet_id: int, page_size: Any = None,
                 include_all: Any = None) -> NS:
            log.bulk.append(sheet_id)
            if sheet_id in failing:
                raise ValueError("bulk listing down")
            call = "listing" if include_all else "probe"
            if (limited or {}).get(sheet_id) == call:
                raise RateLimitExceededError(None, "4003: rate limited")
            return NS(total_count=len(atts[sheet_id]), data=atts[sheet_id])

        def per_row(sheet_id: int, row_id: int) -> NS:
            log.row.append((sheet_id, row_id))
            return NS(data=[
                a for a in atts[sheet_id] if a.parent_id == row_id])

        client = mock.MagicMock()
        client.Attachments.list_all_attachments.side_effect = bulk
        client.Attachments.list_row_attachments.side_effect = per_row
        client.Attachments.delete_attachment.side_effect = (
            lambda sheet_id, att_id: log.deleted.append((sheet_id, att_id)))
        seen = self._drive(rate=0.0, base=0.0, extra=(
            (orch, "TARGET_SHEET_ID", self.TARGET),
            (gwp, "SUBCONTRACTOR_PPP_SHEET_ID", self.PPP),
            (orch, "SUBCONTRACTOR_RATE_VARIANTS_ENABLED", True),
        ), fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (orch, "create_target_sheet_map_with_quarantine",
             {"return_value": ({}, sheets[self.TARGET], frozenset())}),
            (orch, "create_target_sheet_map_for",
             {"return_value": ({}, sheets[self.PPP])}),
        ))
        log.logs = seen["logs"]
        return log

    def _own_older_files(self) -> list[tuple[int, int]]:
        return [(self.TARGET, 1), (self.PPP, 11)]

    def test_row_id_on_both_sheets_keeps_the_listings_apart(self) -> None:
        log = self._run()
        self.assertEqual(log.deleted, self._own_older_files())
        self.assertEqual(log.row, [])
        # One count probe and one listing per sheet, nothing more.
        self.assertEqual(log.bulk, [self.TARGET] * 2 + [self.PPP] * 2)

    def test_ppp_listing_failure_reads_ppp_rows(self) -> None:
        log = self._run(failing=frozenset({self.PPP}))
        self.assertEqual(log.deleted, self._own_older_files())
        self.assertEqual(log.row, [(self.PPP, 1), (self.PPP, 3)])

    def test_target_listing_failure_reads_target_rows(self) -> None:
        log = self._run(failing=frozenset({self.TARGET}))
        self.assertEqual(log.deleted, self._own_older_files())
        self.assertEqual(log.row, [(self.TARGET, 1), (self.TARGET, 2)])

    def test_rate_limited_sheet_is_skipped_and_the_other_cleaned(
        self,
    ) -> None:
        for sheet_id, other_file in (
            (self.TARGET, (self.PPP, 11)), (self.PPP, (self.TARGET, 1)),
        ):
            for call in ("probe", "listing"):
                with self.subTest(sheet=sheet_id, call=call):
                    log = self._run(limited={sheet_id: call})
                    self.assertEqual(log.row, [])
                    self.assertEqual(log.deleted, [other_file])
                    skipped = [
                        m for m in log.logs
                        if "Attachment cleanup skipped for sheet" in m]
                    self.assertEqual(len(skipped), 1)
                    self.assertIn(str(sheet_id), skipped[0])
                    # The run carries on to its last cleanup step.
                    self.assertTrue(any(
                        "Cleanup complete" in m for m in log.logs))

    def test_next_run_cleans_a_skipped_sheet(self) -> None:
        self._run(limited={self.TARGET: "listing"})
        self.assertEqual(self._run().deleted, self._own_older_files())

    def test_one_failing_and_one_rate_limited_sheet(self) -> None:
        log = self._run(
            failing=frozenset({self.PPP}), limited={self.TARGET: "listing"})
        self.assertEqual(log.row, [(self.PPP, 1), (self.PPP, 3)])
        self.assertEqual(log.deleted, [(self.PPP, 11)])


class RateLimitedPreseedDefaultTests(unittest.TestCase):
    def test_other_callers_still_get_an_unseeded_memo(self) -> None:
        """The skip check does not opt in, so a 429 leaves its memo empty
        instead of raising."""
        client = mock.MagicMock()
        client.Attachments.list_all_attachments.side_effect = (
            RateLimitExceededError(None, "4003: rate limited"))
        memo: dict = {}
        self.assertEqual(cleanup._preseed_live_attachment_listings(
            client, SHEET, {1}, memo), (0, 0))
        self.assertEqual(memo, {})


class UnreadableRateLimitTests(unittest.TestCase):
    """A 429 without a readable 4003 body is waited out, then skips the sheet.

    Runs the pipeline's real SDK client with only its transport replaced.
    """

    LIMITED = (
        (429, "text/html", b"<html>Too Many Requests</html>"),
        (429, "application/json", b'{"message": "Too Many Requests"}'),
        (429, "application/json", b"<html>Too Many Requests</html>"),
        (429, "application/json", b""),
    )
    PROBE = (200, "application/json", b'{"totalCount": 1, "data": []}')

    def setUp(self) -> None:
        self.clock = retry_tests._FakeClock()
        patcher = mock.patch("smartsheet.smartsheet.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_listing_reports_it_as_a_rate_limit(self) -> None:
        for reply in self.LIMITED:
            for before in ([], [self.PROBE]):
                with self.subTest(reply=reply, before=before):
                    self.clock.sleeps.clear()
                    client, requested = retry_tests._client_with_replies(
                        [*before, reply])
                    memo: dict = {}
                    with self.assertRaises(RateLimitExceededError):
                        cleanup._preseed_live_attachment_listings(
                            client, SHEET, {1}, memo,
                            raise_on_rate_limit=True)
                    self.assertEqual(memo, {})
                    self.assertEqual(len(requested), len(before) + 3)
                    self.assertEqual(len(self.clock.sleeps), 2)

    def test_the_reset_purge_makes_no_per_row_call(self) -> None:
        for reply in self.LIMITED:
            with self.subTest(reply=reply), \
                    tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(gwp, "OUTPUT_FOLDER", tmp), \
                    self.assertLogs(level="WARNING") as cm:
                client, requested = retry_tests._client_with_replies(
                    [retry_tests._target_sheet_reply(), reply])
                cleanup.purge_existing_hashed_outputs(
                    client, SHEET, None, False)
                # The sheet, then the count probe three times.
                self.assertEqual(len(requested), 4)
                self.assertFalse(any("/rows/" in url for url in requested))
                self.assertTrue(any(
                    "Remote hash reset skipped" in r.getMessage()
                    for r in cm.records))

    def test_another_http_error_still_seeds_nothing(self) -> None:
        client, _ = retry_tests._client_with_replies(
            [(400, "text/html", b"<html>Bad Request</html>")])
        self.assertEqual(cleanup._preseed_live_attachment_listings(
            client, SHEET, {1}, {}, raise_on_rate_limit=True), (0, 0))


class RateLimitedSheetTests(unittest.TestCase):
    """A delete or row lookup still rate limited after its waits ends the
    work on that sheet: each further one could wait two more minutes."""

    LIMITED = RateLimitExceededError(None, "4003: rate limited")
    OLD = "WR_90101_WeekEnding_110126_User_Test_Person.xlsx"

    def _calls(self, error: Exception, run: Any) -> tuple[int, list[str]]:
        # Two weeks with one older copy each.
        atts = [
            _att(week * 10 + day, 1, name, day)
            for week, name in enumerate((NAME_A, self.OLD))
            for day in (1, 2)]
        client = _Client(atts, [1])
        delete = mock.Mock(side_effect=error)
        client.Attachments.delete_attachment = delete
        with self.assertLogs(level="WARNING") as cm:
            run(client)
        return delete.call_count, [r.getMessage() for r in cm.records]

    def _purge(self, client: _Client) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gwp, "OUTPUT_FOLDER", tmp):
            cleanup.purge_existing_hashed_outputs(client, SHEET, None, False)

    def _cleanup(self, client: _Client, **kwargs: Any) -> None:
        cleanup.cleanup_untracked_sheet_attachments(
            client, SHEET, set(), False, keep_historical=False,
            attachment_cache={1: client.atts}, target_sheet=client.sheet,
            **kwargs)

    def test_the_first_rate_limited_delete_is_the_last(self) -> None:
        def off_contract(client: _Client) -> None:
            self._cleanup(client, variant_whitelist={"reduced_sub"})

        for run, others in (
            (self._purge, 4), (self._cleanup, 2), (off_contract, 4),
        ):
            with self.subTest(run=run):
                calls, logs = self._calls(self.LIMITED, run)
                self.assertEqual(calls, 1)
                self.assertTrue(any(
                    "Stopped removing attachments" in m for m in logs))
                # Any other error still only skips its own file.
                calls, logs = self._calls(ValueError("no"), run)
                self.assertEqual(calls, others)

    def test_the_first_rate_limited_row_lookup_is_the_last(self) -> None:
        # Greptile + Copilot review (PR #466): the bulk listing failed for
        # another reason, so each row is looked up on its own.
        for run in (
            self._purge,
            lambda client: cleanup.cleanup_untracked_sheet_attachments(
                client, SHEET, set(), False, keep_historical=False,
                attachment_cache={}, target_sheet=client.sheet),
        ):
            for error, lookups in ((self.LIMITED, 2), (ValueError("no"), 3)):
                with self.subTest(run=run, error=error):
                    client = _Client(
                        [_att(1, 1), _att(2, 1, day=2), _att(3, 3)],
                        [1, 2, 3], bulk_fails=True)
                    rows: list[int] = []

                    def look_up(sheet_id: int, row_id: int) -> NS:
                        rows.append(row_id)
                        if row_id == 2:
                            raise error
                        return client._row(sheet_id, row_id)

                    client.Attachments.list_row_attachments = look_up
                    run(client)
                    self.assertEqual(len(rows), lookups)
                    # What was found before the limit was still removed.
                    self.assertIn(1, client.deleted)


class ResetPurgeRunTests(reserve_tests._MainDriver):
    """A reset whose purge listing fails, through ``main()``.

    TARGET row 1 holds the prior file of both groups and one file that
    matches no current group. The upload step's real delete runs.
    """

    TARGET, PPP = 1, 2  # the driver uploads to sheet 1
    ORPHAN = "WR_90999_WeekEnding_122726_User_Test_Person.xlsx"
    PPP_NAME = PerSheetCleanupCacheTests.PPP_NAME

    def _run(self, failure: Exception | None, **settings: Any) -> NS:
        """``failure`` is raised by TARGET's listing until generation
        starts, so it hits the purge and not the end-of-run cleanup."""
        from pipeline import orchestrate as orch

        wrs = (reserve_tests.WR_A, reserve_tests.WR_B)
        week = "122726"
        who = "Test_Person"
        prior = [f"WR_{wr}_WeekEnding_{week}_User_{who}.xlsx" for wr in wrs]
        atts = {
            self.TARGET: [
                _att(i, 1, name) for i, name in
                enumerate([*prior, self.ORPHAN], start=1)],
            self.PPP: [
                _att(11, 1, self.PPP_NAME, day=1),
                _att(12, 1, self.PPP_NAME, day=2)],
        }
        sheets = {sid: NS(rows=[NS(id=1)]) for sid in atts}
        log = NS(events=[], row_in_purge=[], purging=True)
        ids = itertools.count(100)

        def bulk(sheet_id: int, page_size: Any = None,
                 include_all: Any = None) -> NS:
            if failure and log.purging and sheet_id == self.TARGET:
                raise failure
            data = list(atts[sheet_id])
            return NS(total_count=len(data), data=data)

        def per_row(sheet_id: int, row_id: int) -> NS:
            if log.purging:
                log.row_in_purge.append((sheet_id, row_id))
            return NS(data=[
                a for a in atts[sheet_id] if a.parent_id == row_id])

        def remove(sheet_id: int, att_id: int) -> None:
            phase = "purge" if log.purging else "run"
            log.events.append((phase, "delete", sheet_id, att_id))
            atts[sheet_id] = [a for a in atts[sheet_id] if a.id != att_id]

        def attach(sheet_id: int, row_id: int, file: tuple) -> NS:
            log.events.append(("run", "attach", sheet_id, file[0]))
            atts[sheet_id].append(_att(next(ids), row_id, file[0], day=9))
            return NS(result=NS(id=1, name=file[0]))

        real_purge = orch._run_reset_purge

        def purge(*a: Any, **k: Any) -> bool:
            try:
                return real_purge(*a, **k)
            finally:
                log.purging = False

        def tasks(**k: Any) -> list[dict[str, Any]]:
            return [{
                **{key: k[key] for key in (
                    "group_key", "wr_num", "data_hash", "variant")},
                "week_raw": week, "target_row": NS(id=1),
                "target_sheet_id": self.TARGET, "identifier": who,
                "file_identifier": who, "excel_path": str(Path(__file__)),
                "filename": prior[wrs.index(k["wr_num"])],
            }]

        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = lambda sid, **_k: sheets[sid]
        client.Attachments.list_all_attachments.side_effect = bulk
        client.Attachments.list_row_attachments.side_effect = per_row
        client.Attachments.delete_attachment.side_effect = remove
        client.Attachments.attach_file_to_row.side_effect = attach
        seen = self._drive(rate=0.0, base=0.0, extra=(
            (orch, "TARGET_SHEET_ID", self.TARGET),
            (gwp, "SUBCONTRACTOR_PPP_SHEET_ID", self.PPP),
            (orch, "SUBCONTRACTOR_RATE_VARIANTS_ENABLED", True),
            # Every group's stored hash matches: only the reset
            # regenerates it.
            (orch, "HISTORY_SKIP_ENABLED", True),
            (orch, "ATTACHMENT_REQUIRED_FOR_SKIP", False),
            (gwp, "SUPABASE_HASH_STORE_AUTHORITATIVE", True),
        ) + tuple(
            (orch, name, value) for name, value in settings.items()
        ), fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (orch, "_run_reset_purge", {"side_effect": purge}),
            (orch, "_resolve_unchanged_for_skip", {"return_value": True}),
            (orch, "_build_upload_tasks_for_group", {"side_effect": tasks}),
            (orch, "delete_old_excel_attachments",
             {"side_effect": cleanup.delete_old_excel_attachments}),
            (orch, "create_target_sheet_map_with_quarantine",
             {"return_value": (
                 {wr: NS(id=1) for wr in wrs}, sheets[self.TARGET],
                 frozenset())}),
            (orch, "create_target_sheet_map_for",
             {"return_value": ({}, sheets[self.PPP])}),
        ))
        log.excel, log.logs = seen["excel"], seen["logs"]
        log.wrs, log.prior = wrs, prior
        log.names = {
            sid: sorted(a.name for a in left) for sid, left in atts.items()}
        return log

    def _limited(self) -> RateLimitExceededError:
        return RateLimitExceededError(None, "4003: rate limited")

    def test_without_a_reset_nothing_is_regenerated(self) -> None:
        self.assertEqual(self._run(None).excel, [])

    def test_rate_limited_purge_still_regenerates_and_replaces(
        self,
    ) -> None:
        for settings in (
            {"RESET_HASH_HISTORY": True},
            {"RESET_WR_LIST": {reserve_tests.WR_A, reserve_tests.WR_B}},
        ):
            with self.subTest(settings=settings):
                log = self._run(self._limited(), **settings)
                self.assertEqual(log.row_in_purge, [])
                self.assertEqual(
                    [e for e in log.events if e[0] == "purge"], [])
                self.assertEqual(sorted(log.excel), sorted(log.wrs))
                # Each upload deletes its own prior file, then attaches.
                target = [e[1:] for e in log.events if e[2] == self.TARGET]
                for att_id, name in enumerate(log.prior, start=1):
                    self.assertLess(
                        target.index(("delete", self.TARGET, att_id)),
                        target.index(("attach", self.TARGET, name)))
                # The file matching no current group stays; the PPP sheet
                # still gets its end-of-run cleanup.
                self.assertEqual(
                    log.names[self.TARGET],
                    sorted([*log.prior, self.ORPHAN]))
                self.assertEqual(log.names[self.PPP], [self.PPP_NAME])
                self.assertEqual(len([
                    m for m in log.logs
                    if "Remote hash reset skipped for sheet 1:" in m]), 1)

    def test_a_later_run_leaves_the_file_and_a_later_reset_removes_it(
        self,
    ) -> None:
        kept = self._run(None)
        self.assertIn(self.ORPHAN, kept.names[self.TARGET])
        purged = self._run(None, RESET_HASH_HISTORY=True)
        self.assertEqual(purged.names[self.TARGET], sorted(purged.prior))

    def test_other_listing_failure_purges_row_by_row(self) -> None:
        log = self._run(
            ValueError("bulk listing down"), RESET_HASH_HISTORY=True)
        self.assertEqual(log.row_in_purge, [(self.TARGET, 1)])
        self.assertEqual(
            sorted(e[3] for e in log.events if e[0] == "purge"), [1, 2, 3])
        self.assertEqual(log.names[self.TARGET], sorted(log.prior))


class PerSheetGroupLoopCacheTests(reserve_tests._MainDriver):
    """The skip check and the upload delete step read their own sheet.

    One reduced_sub group whose target row has ID 1 on both sheets. A live
    listing returns attachment ``sheet * 100``; the stub group_state holds
    for the same row is ``sheet * 100 + 1``.
    """

    TARGET, PPP = 1, 2  # the driver's upload legs use these sheet IDs

    def _run(self, *, unchanged: bool, failing: int | None = None,
             ) -> list[tuple[int, list[int]]]:
        from pipeline import orchestrate as orch

        wr = reserve_tests.WR_A
        rows = reserve_tests._group(wr)
        for row in rows:
            row["__variant"] = "reduced_sub"
        read: list[tuple[int, list[int]]] = []

        def bulk(sheet_id: int, page_size: Any = None,
                 include_all: Any = None) -> NS:
            if sheet_id == failing:
                raise ValueError("bulk listing down")
            return NS(total_count=1, data=[_att(sheet_id * 100, 1)])

        def record(_client: Any, sheet_id: int, *_a: Any,
                   **k: Any) -> None:
            read.append(
                (sheet_id, [a.id for a in k["cached_attachments"]]))

        def exists(*a: Any, **k: Any) -> bool:
            record(*a, **k)
            return True

        def delete(*a: Any, **k: Any) -> tuple[int, bool]:
            record(*a, **k)
            return 0, False

        client = mock.MagicMock()
        client.Attachments.list_all_attachments.side_effect = bulk
        client.Attachments.list_row_attachments.side_effect = (
            lambda sheet_id, row_id: NS(data=[_att(sheet_id * 100, row_id)]))
        stubs = {wr: [
            {"target_sheet_id": sid, "attachment_id": sid * 100 + 1,
             "attachment_name": NAME_A}
            for sid in (self.TARGET, self.PPP)
        ]}
        sheet = NS(rows=[NS(id=1)])
        self._drive(rate=0.0, base=0.0, legs=2, extra=(
            (orch, "TARGET_SHEET_ID", self.TARGET),
            (gwp, "SUBCONTRACTOR_PPP_SHEET_ID", self.PPP),
            (orch, "SUBCONTRACTOR_RATE_VARIANTS_ENABLED", True),
            (orch, "ATTACHMENT_REQUIRED_FOR_SKIP", True),
        ), fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (orch, "group_source_rows", {"return_value": {"g": rows}}),
            (orch, "create_target_sheet_map_with_quarantine",
             {"return_value": ({wr: NS(id=1)}, sheet, frozenset())}),
            (orch, "create_target_sheet_map_for",
             {"return_value": ({wr: NS(id=1)}, sheet)}),
            (orch._mem_reader, "get_group_state_attachments_by_wr",
             {"return_value": stubs}),
            (orch, "_resolve_unchanged_for_skip",
             {"return_value": unchanged}),
            (orch, "_has_existing_week_attachment", {"side_effect": exists}),
            (orch, "delete_old_excel_attachments", {"side_effect": delete}),
            (orch, "cleanup_untracked_sheet_attachments", {}),
        ))
        return read

    def test_skip_check_reads_each_sheets_own_listing(self) -> None:
        own = [(self.TARGET, [100]), (self.PPP, [200])]
        for failing in (None, self.TARGET, self.PPP):
            with self.subTest(failing=failing):
                self.assertEqual(
                    self._run(unchanged=True, failing=failing), own)

    def test_upload_delete_reads_each_sheets_own_files(self) -> None:
        self.assertEqual(
            sorted(self._run(unchanged=False)),
            [(self.TARGET, [101]), (self.PPP, [201])])


class EnumFallbackSeedingTests(unittest.TestCase):
    def test_rows_are_not_recorded_empty_without_the_enum_import(
        self,
    ) -> None:
        """Without the SDK's enum module, every parent-type form the SDK
        can return still puts a row's attachments on that row."""
        import builtins

        from smartsheet.models.attachment import Attachment
        from smartsheet.models.enums.attachment_parent_type import (
            AttachmentParentType,
        )

        real_import = builtins.__import__

        def blocked(name: str, *a: Any, **k: Any) -> Any:
            if name.endswith("attachment_parent_type"):
                raise ImportError("simulated SDK relocation")
            return real_import(name, *a, **k)

        wrapped = Attachment({"id": 1, "parentId": 1, "parentType": "ROW"})
        for parent_type in (
            AttachmentParentType.ROW, wrapped.parent_type, "ROW",
        ):
            atts = [
                NS(id=1, parent_id=1, parent_type=parent_type),
                NS(id=2, parent_id=1,
                   parent_type=AttachmentParentType.SHEET),
            ]
            client = mock.MagicMock()
            client.Attachments.list_all_attachments.return_value = NS(
                total_count=2, data=atts)
            memo: dict = {}
            with self.subTest(parent_type=type(parent_type).__name__), \
                    mock.patch.object(builtins, "__import__", blocked):
                cleanup._preseed_live_attachment_listings(
                    client, SHEET, {1}, memo)
                self.assertEqual([a.id for a in memo[1]], [1])


class ClientRateLimitWiringTests(reserve_tests._MainDriver):
    def test_client_gets_the_backoff_and_the_run_logs_the_count(self) -> None:
        from pipeline import orchestrate as orch
        from pipeline.retry import RateLimitAwareBackoff

        made: list = []

        def make(*a: Any, **k: Any) -> mock.MagicMock:
            made.append(k.get("max_retry_time"))
            client = mock.MagicMock()

            def attach(*_a: Any, **_k: Any) -> mock.MagicMock:
                made[0].calc_backoff(1, 0.0, NS(code=4003))
                return mock.MagicMock()

            client.Attachments.attach_file_to_row.side_effect = attach
            return client

        def limited_cleanup(*_a: Any, **_k: Any) -> None:
            made[0].calc_backoff(1, 0.0, NS(code=4003))

        seen = self._drive(rate=0.0, base=0.0, fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"side_effect": make}),
            (orch, "cleanup_untracked_sheet_attachments",
             {"side_effect": limited_cleanup}),
        ))
        self.assertIsInstance(made[0], RateLimitAwareBackoff)
        self.assertTrue(any(
            "rate limits (429) during uploads: 2" in m
            for m in seen["logs"]))
        # The run total includes the one hit during cleanup.
        self.assertTrue(any(
            "rate limits (429) this run: 3" in m for m in seen["logs"]))


if __name__ == "__main__":
    unittest.main()
