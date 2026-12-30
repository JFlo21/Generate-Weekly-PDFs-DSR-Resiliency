"""Source sheets over Smartsheet's 500,000-cell limit (API 5732).

2026-12 outage: one source sheet reached 5,909 rows x 85 columns
(502,265 cells). Smartsheet then refused every UNPAGED read of it with
API 5732, discovery could not validate it, and the INC-05 fail-closed
guard aborted every run for four days. Paged reads of the same sheet
kept working (verified read-only against the live sheet).

These tests pin the fallback: a 5732 on the validation read or on the
full row fetch is answered with a paged read of the same sheet, and the
paged read fails closed when its pages disagree. Every other error
keeps its unchanged failure path.
"""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

import smartsheet.exceptions as ss_exc
from smartsheet.models import Error, Sheet

import generate_weekly_pdfs as gwp
from pipeline import discovery, fetch, observability, retry
from pipeline import foreman_notes as fn

_CELL_LIMIT_MESSAGE = (
    "You have reached the cell limit of 500,000 cells for this sheet."
)


def _api_error(code: int, status: int = 400) -> ss_exc.ApiError:
    """A real SDK ApiError carrying ``code`` (5732 = cell limit)."""
    error = Error({"result": {
        "code": code, "errorCode": code, "statusCode": status,
        "message": _CELL_LIMIT_MESSAGE, "shouldRetry": False,
    }})
    return ss_exc.ApiError(error, _CELL_LIMIT_MESSAGE)


def _page(row_ids, *, total, version=7, name="Over Limit Sheet"):
    """One paged ``get_sheet`` response as a real SDK ``Sheet``."""
    return Sheet({
        "id": 4242, "name": name, "version": version,
        "totalRowCount": total,
        "rows": [{"id": rid, "cells": []} for rid in row_ids],
    })


def _paged_client(pages_by_number):
    """Client whose paged reads come from ``pages_by_number``.

    A value may be a zero-argument factory; it is then called per
    request, as the API returns a fresh object for every read.
    """
    client = mock.MagicMock()

    def _get_sheet(_sheet_id, **kwargs):
        page = pages_by_number[kwargs["page"]]
        return page() if callable(page) else page

    client.Sheets.get_sheet.side_effect = _get_sheet
    return client


class CellLimitErrorDetectionTests(unittest.TestCase):

    def test_api_error_5732_is_a_cell_limit_error(self):
        self.assertTrue(retry.is_cell_limit_error(_api_error(5732)))

    def test_other_api_error_codes_are_not(self):
        for code in (4000, 1006, 1002, 0):
            with self.subTest(code=code):
                self.assertFalse(
                    retry.is_cell_limit_error(_api_error(code)))

    def test_non_api_exceptions_are_not(self):
        self.assertFalse(retry.is_cell_limit_error(RuntimeError("5732")))

    def test_cell_limit_error_is_never_retried(self):
        # Smartsheet marks 5732 shouldRetry=false; retrying it only
        # burns the time budget before the paged fallback starts.
        func = mock.Mock(side_effect=_api_error(5732))
        with mock.patch.object(retry.time, "sleep") as sleep, \
                self.assertRaises(ss_exc.ApiError):
            retry.smartsheet_call_with_retry(func, 4242)
        self.assertEqual(func.call_count, 1)
        sleep.assert_not_called()


class PagedReadTests(unittest.TestCase):

    def test_pages_are_joined_in_sheet_order(self):
        client = _paged_client({
            1: _page([1, 2], total=5),
            2: _page([3, 4], total=5),
            3: _page([5], total=5),
        })

        sheet = retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertEqual([row.id for row in sheet.rows], [1, 2, 3, 4, 5])
        self.assertEqual(sheet.name, "Over Limit Sheet")
        self.assertEqual(client.Sheets.get_sheet.call_count, 3)

    def test_read_arguments_reach_every_page(self):
        client = _paged_client({
            1: _page([1, 2], total=3),
            2: _page([3], total=3),
        })

        retry.get_sheet_paged(
            client, 4242, page_size=2, column_ids="7,8")

        self.assertEqual(client.Sheets.get_sheet.call_args_list, [
            mock.call(4242, page_size=2, page=1, column_ids="7,8"),
            mock.call(4242, page_size=2, page=2, column_ids="7,8"),
        ])

    def test_single_page_sheet_costs_one_request(self):
        client = _paged_client({1: _page([1, 2], total=2)})

        sheet = retry.get_sheet_paged(client, 4242, page_size=2000)

        self.assertEqual(len(sheet.rows), 2)
        self.assertEqual(client.Sheets.get_sheet.call_count, 1)

    def test_empty_sheet_costs_one_request(self):
        client = _paged_client({1: _page([], total=0)})

        sheet = retry.get_sheet_paged(client, 4242, page_size=2000)

        self.assertEqual(len(sheet.rows), 0)
        self.assertEqual(client.Sheets.get_sheet.call_count, 1)

    def test_filtered_read_continues_past_an_empty_page(self):
        # Smartsheet pages by row position and filters inside each
        # page: on the live sheet page 1 of a rows_modified_since read
        # was empty while page 2 held 20 rows.
        client = _paged_client({
            1: _page([], total=6),
            2: _page([4], total=6),
            3: _page([5, 6], total=6),
        })

        sheet = retry.get_sheet_paged(
            client, 4242, page_size=2,
            rows_modified_since="2026-12-20T00:00:00Z")

        self.assertEqual([row.id for row in sheet.rows], [4, 5, 6])

    def test_abbreviated_response_is_returned_as_is(self):
        # An unchanged if_version_after probe carries a version only.
        probe = Sheet({"version": 7})
        client = _paged_client({1: probe})

        sheet = retry.get_sheet_paged(
            client, 4242, page_size=2, if_version_after=7)

        self.assertIs(sheet, probe)
        self.assertEqual(client.Sheets.get_sheet.call_count, 1)

    def test_full_read_without_a_row_total_raises(self):
        # Without if_version_after a response that omits the row
        # total cannot say how many pages exist, so page 1 must never
        # be returned as the whole sheet.
        client = _paged_client({
            1: lambda: Sheet({"version": 7, "rows": [{"id": 1}]}),
        })

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as raised:
            retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertIn("no total row count", str(raised.exception))
        self.assertEqual(
            client.Sheets.get_sheet.call_count,
            retry._PAGED_READ_MAX_PASSES)

    def test_full_read_without_a_version_raises(self):
        # Two missing versions compare equal, so pages without one
        # could never show that the sheet changed between them.
        client = _paged_client({
            1: lambda: Sheet({
                "totalRowCount": 4, "rows": [{"id": 1}, {"id": 2}]}),
            2: lambda: Sheet({
                "totalRowCount": 4, "rows": [{"id": 3}, {"id": 4}]}),
        })

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as raised:
            retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertIn("no sheet version", str(raised.exception))

    def test_version_change_between_pages_restarts_the_read(self):
        responses = iter([
            _page([1, 2], total=4, version=7),
            _page([2, 3], total=4, version=8),   # sheet edited mid-read
            _page([1, 2], total=4, version=8),
            _page([3, 4], total=4, version=8),
        ])
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = lambda *_a, **_k: next(
            responses)

        with self.assertLogs(level="WARNING") as logs:
            sheet = retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertEqual([row.id for row in sheet.rows], [1, 2, 3, 4])
        self.assertEqual(sheet.version, 8)
        self.assertTrue(
            any("version changed between pages" in line
                for line in logs.output))

    def test_pages_that_never_agree_raise_instead_of_returning(self):
        versions = iter(range(100))
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = lambda *_a, **_k: _page(
            [1, 2], total=4, version=next(versions))

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as cm:
            retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertIn("stayed inconsistent", str(cm.exception))
        self.assertIn("4242", str(cm.exception))

    def test_unfiltered_read_short_of_the_row_total_raises(self):
        client = _paged_client({
            1: lambda: _page([1, 2], total=4),
            2: lambda: _page([3], total=4),   # one row missing
        })

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as cm:
            retry.get_sheet_paged(client, 4242, page_size=2)

        self.assertIn("pages held 3 rows, sheet reports 4",
                      str(cm.exception))


class _DiscoveryHarness(unittest.TestCase):
    """Drive ``discover_source_sheets`` for one LIMITED_SHEET_IDS id."""

    SID = 111222

    def setUp(self):
        self._saved_sub = gwp.SUBCONTRACTOR_FOLDER_IDS
        self._saved_orig = gwp.ORIGINAL_CONTRACT_FOLDER_IDS
        gwp.SUBCONTRACTOR_FOLDER_IDS = []
        gwp.ORIGINAL_CONTRACT_FOLDER_IDS = []
        self._saved_limited = os.environ.get("LIMITED_SHEET_IDS")
        os.environ["LIMITED_SHEET_IDS"] = str(self.SID)

    def tearDown(self):
        gwp.SUBCONTRACTOR_FOLDER_IDS = self._saved_sub
        gwp.ORIGINAL_CONTRACT_FOLDER_IDS = self._saved_orig
        if self._saved_limited is None:
            os.environ.pop("LIMITED_SHEET_IDS", None)
        else:
            os.environ["LIMITED_SHEET_IDS"] = self._saved_limited

    @staticmethod
    def _validation_sheet(total_rows=10, column_count=1):
        columns = [SimpleNamespace(
            id=55, title="Weekly Reference Logged Date", type="DATE")]
        columns += [
            SimpleNamespace(id=100 + i, title=f"Extra {i}",
                            type="TEXT_NUMBER")
            for i in range(column_count - 1)
        ]
        return SimpleNamespace(
            id=_DiscoveryHarness.SID, name="Intake Sheet",
            columns=columns, rows=[], total_row_count=total_rows)

    @staticmethod
    def _client(get_sheet):
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = get_sheet
        client.Sheets.list_sheets.return_value = SimpleNamespace(data=[])
        return client

    @staticmethod
    def _discover(client):
        with mock.patch.object(
            discovery, "_FOLDER_DISCOVERED_SUB_IDS", set()
        ), mock.patch.object(
            discovery, "_FOLDER_DISCOVERED_ORIG_IDS", set()
        ), mock.patch(
            "pipeline.discovery.get_sheet_watermarks", return_value={},
        ):
            return discovery.discover_source_sheets(client)


class DiscoveryOverCellLimitTests(_DiscoveryHarness):

    def _over_limit_client(self, paged_result):
        def _get_sheet(_sid, **kwargs):
            if "page" not in kwargs:
                raise _api_error(5732)
            if isinstance(paged_result, BaseException):
                raise paged_result
            return paged_result

        return self._client(_get_sheet)

    def test_over_limit_sheet_is_discovered_through_a_paged_read(self):
        client = self._over_limit_client(
            self._validation_sheet(total_rows=5909, column_count=85))

        with self.assertLogs(level="WARNING"):
            found = self._discover(client)

        self.assertEqual([s["id"] for s in found], [self.SID])
        self.assertEqual(
            found[0]["column_mapping"]["Weekly Reference Logged Date"], 55)
        self.assertEqual(client.Sheets.get_sheet.call_args_list[:2], [
            mock.call(self.SID, row_numbers=[1, 2, 3]),
            mock.call(self.SID, page_size=3, page=1),
        ])

    def test_over_limit_sheet_is_named_in_an_actionable_warning(self):
        client = self._over_limit_client(
            self._validation_sheet(total_rows=5909, column_count=85))

        with self.assertLogs(level="WARNING") as logs:
            self._discover(client)

        warning = next(
            line for line in logs.output if "over cell limit" in line)
        self.assertIn("Intake Sheet", warning)
        self.assertIn("5,909 rows x 85 columns = 502,265 cells", warning)
        self.assertIn(
            "Read in pages this run; archive rows or delete unused "
            "columns", warning)

    def test_over_limit_sheet_raises_a_sentry_warning(self):
        client = self._over_limit_client(
            self._validation_sheet(total_rows=5909, column_count=85))

        with mock.patch.object(
            discovery, "sentry_capture_sheet_over_cell_limit"
        ) as capture, self.assertLogs(level="WARNING"):
            self._discover(client)

        capture.assert_called_once_with(self.SID, "discovery")

    def test_failed_paged_read_still_aborts_the_run(self):
        # Fail-closed is unchanged: if the fallback cannot read the
        # sheet either, the INC-05 guard still stops the run.
        client = self._over_limit_client(RuntimeError("transport down"))

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as cm:
            self._discover(client)

        self.assertIn(str(self.SID), str(cm.exception))
        self.assertIn("fail-closed guard", str(cm.exception))

    def test_other_api_errors_never_trigger_a_paged_read(self):
        client = self._client(mock.Mock(side_effect=_api_error(1006)))

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError):
            self._discover(client)

        for call in client.Sheets.get_sheet.call_args_list:
            self.assertNotIn("page", call.kwargs)


class DiscoveryCellCapacityWarningTests(_DiscoveryHarness):

    def _capacity_lines(self, total_rows, column_count):
        sheet = self._validation_sheet(total_rows, column_count)
        client = self._client(lambda _sid, **_kwargs: sheet)
        with self.assertLogs(level="INFO") as logs:
            self._discover(client)
        return [line for line in logs.output if "cell limit" in line]

    def test_sheet_at_ninety_percent_logs_a_near_limit_warning(self):
        lines = self._capacity_lines(total_rows=4500, column_count=100)

        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("WARNING"))
        self.assertIn("near cell limit", lines[0])
        self.assertIn("450,000 cells, 90.0%", lines[0])

    def test_sheet_below_ninety_percent_logs_nothing(self):
        self.assertEqual(
            self._capacity_lines(total_rows=4499, column_count=100), [])

    def test_sheet_exactly_at_the_limit_is_near_not_over(self):
        lines = self._capacity_lines(total_rows=5000, column_count=100)

        self.assertEqual(len(lines), 1)
        self.assertIn("near cell limit", lines[0])

    def test_over_limit_count_without_paging_never_claims_pages(self):
        # The count says "over" but the unpaged read succeeded: the
        # line must not tell operators the sheet was read in pages.
        lines = self._capacity_lines(total_rows=5001, column_count=100)

        self.assertEqual(len(lines), 1)
        self.assertIn("over cell limit", lines[0])
        self.assertNotIn("in pages", lines[0])
        self.assertIn("delete unused columns", lines[0])

    def test_response_without_a_row_total_logs_nothing(self):
        sheet = self._validation_sheet()
        del sheet.total_row_count
        client = self._client(lambda _sid, **_kwargs: sheet)

        with self.assertLogs(level="INFO") as logs:
            found = self._discover(client)

        self.assertEqual(len(found), 1)
        self.assertFalse(any("cell limit" in line for line in logs.output))


class FetchOverCellLimitTests(unittest.TestCase):

    SOURCE = {
        "id": 4242, "name": "Over Limit Sheet",
        "column_mapping": {"Work Request #": 1},
    }

    @staticmethod
    def _mock_page(row_ids, *, total, version=7):
        page = mock.Mock()
        page.version = version
        page.total_row_count = total
        page.rows = [
            mock.Mock(id=rid, modified_at=None, cells=[])
            for rid in row_ids
        ]
        return page

    def _client(self, pages_by_number):
        client = mock.MagicMock()

        def _get_sheet(_sheet_id, **kwargs):
            if "page" not in kwargs:
                raise _api_error(5732)
            return pages_by_number[kwargs["page"]]

        client.Sheets.get_sheet.side_effect = _get_sheet
        return client

    def test_full_read_falls_back_to_pages_and_reads_every_row(self):
        client = self._client({
            1: self._mock_page(range(1, 2001), total=2500),
            2: self._mock_page(range(2001, 2501), total=2500),
        })
        read_sheets = []
        real_paged = fetch.get_sheet_paged

        def _spy(*args, **kwargs):
            sheet = real_paged(*args, **kwargs)
            read_sheets.append(sheet)
            return sheet

        with mock.patch.object(fetch, "get_sheet_paged", side_effect=_spy), \
                self.assertLogs(level="WARNING") as logs:
            fetch.get_all_source_rows(client, [self.SOURCE])

        self.assertEqual(len(read_sheets), 1)
        self.assertEqual(
            [row.id for row in read_sheets[0].rows], list(range(1, 2501)))
        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())
        self.assertEqual(client.Sheets.get_sheet.call_args_list, [
            mock.call(4242, column_ids="1"),
            mock.call(4242, page_size=2000, page=1, column_ids="1"),
            mock.call(4242, page_size=2000, page=2, column_ids="1"),
        ])
        self.assertTrue(any(
            "over Smartsheet's cell limit" in line
            and "Over Limit Sheet" in line for line in logs.output))

    def test_telemetry_failure_never_drops_a_paged_sheet(self):
        # The paged read succeeded; a Sentry or span error afterwards
        # must not turn it into a failed (dropped) sheet.
        client = self._client({
            1: self._mock_page(range(1, 2001), total=2500),
            2: self._mock_page(range(2001, 2501), total=2500),
        })

        with mock.patch.object(
                fetch, "sentry_capture_sheet_over_cell_limit",
                side_effect=RuntimeError("sentry down")), \
                self.assertLogs(level="WARNING") as logs:
            fetch.get_all_source_rows(client, [self.SOURCE])

        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())
        self.assertTrue(any(
            "telemetry failed" in line for line in logs.output))

    def test_span_annotation_failure_never_drops_a_paged_sheet(self):
        # The span annotations after the read are telemetry too: one
        # that raises must not send the sheet to the drop handler.
        client = self._client({
            1: self._mock_page(range(1, 2001), total=2500),
            2: self._mock_page(range(2001, 2501), total=2500),
        })
        span = mock.MagicMock()

        def _set_data(key, _value):
            if key == "row_count":
                raise RuntimeError("span closed")

        span.set_data.side_effect = _set_data
        span_cm = mock.MagicMock()
        span_cm.__enter__.return_value = span
        span_cm.__exit__.return_value = False

        with mock.patch.object(
                fetch.sentry_sdk, "start_span", return_value=span_cm), \
                self.assertLogs(level="WARNING") as logs:
            fetch.get_all_source_rows(client, [self.SOURCE])

        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())
        self.assertTrue(any(
            "span annotation failed" in line for line in logs.output))

    def _never_consistent_client(self, healthy=None):
        # The over-limit sheet's pages never agree on a version; an
        # optional second sheet reads cleanly without paging.
        versions = iter(range(100))
        client = mock.MagicMock()

        def _get_sheet(sheet_id, **kwargs):
            if healthy is not None and sheet_id == healthy["id"]:
                return self._mock_page([901, 902], total=2)
            if "page" not in kwargs:
                raise _api_error(5732)
            return self._mock_page(
                [1, 2], total=4000, version=next(versions))

        client.Sheets.get_sheet.side_effect = _get_sheet
        return client

    def test_failed_paged_read_aborts_the_fetch(self):
        # Fail-closed: a paged read that cannot be trusted stops the
        # run before purge or generation, as discovery did before the
        # paged fallback existed. It is never a short row set.
        client = self._never_consistent_client()

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as raised:
            fetch.get_all_source_rows(client, [self.SOURCE])

        self.assertIn("4242", str(raised.exception))
        self.assertIn("incomplete billing input", str(raised.exception))
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {4242})

    def test_failed_paged_read_aborts_even_when_other_sheets_read(self):
        # The other sheets' rows must not let the run carry on: a WR
        # shared with the over-limit sheet would be regenerated
        # without that sheet's billing rows.
        healthy = {
            "id": 5151, "name": "Healthy Sheet",
            "column_mapping": {"Work Request #": 1},
        }
        client = self._never_consistent_client(healthy=healthy)

        with self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError) as raised:
            fetch.get_all_source_rows(client, [healthy, self.SOURCE])

        self.assertIn("4242", str(raised.exception))
        self.assertNotIn("5151", str(raised.exception))
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {4242})

    def test_paged_read_api_failure_aborts_the_fetch(self):
        # Any failure of the paged read counts, not only disagreeing
        # pages: here the paged read itself errors.
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = _api_error(5732)

        with mock.patch.object(
                fetch, "get_sheet_paged",
                side_effect=_api_error(1006)), \
                self.assertLogs(level="WARNING"), \
                self.assertRaises(RuntimeError):
            fetch.get_all_source_rows(client, [self.SOURCE])

    def test_other_api_errors_never_trigger_a_paged_read(self):
        client = mock.MagicMock()
        client.Sheets.get_sheet.side_effect = _api_error(1006)

        with mock.patch.object(fetch, "get_sheet_paged") as paged, \
                self.assertLogs(level="WARNING"):
            fetch.get_all_source_rows(client, [self.SOURCE])

        paged.assert_not_called()
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {4242})


class OverCellLimitSentryEventTests(unittest.TestCase):

    def test_event_is_tagged_for_the_frame_variable_scrub(self):
        self.assertIn(
            "sheet_over_cell_limit", observability._FRAME_SCRUB_LOCATIONS)

    def test_event_carries_sheet_id_and_phase_only(self):
        with mock.patch.object(observability, "SENTRY_DSN", "dsn"), \
                mock.patch.object(observability, "sentry_sdk") as sdk:
            observability.sentry_capture_sheet_over_cell_limit(
                4242, "discovery")

        scope = sdk.isolation_scope.return_value.__enter__.return_value
        scope.set_tag.assert_any_call(
            "error_location", "sheet_over_cell_limit")
        scope.set_tag.assert_any_call("sheet_id", "4242")
        scope.set_tag.assert_any_call("phase", "discovery")
        message = sdk.capture_message.call_args.args[0]
        self.assertIn("4242", message)
        self.assertEqual(
            sdk.capture_message.call_args.kwargs, {"level": "warning"})

    def test_sentry_failure_is_swallowed(self):
        # Telemetry must never fail the sheet read that precedes it.
        with mock.patch.object(observability, "SENTRY_DSN", "dsn"), \
                mock.patch.object(observability, "sentry_sdk") as sdk, \
                self.assertLogs(level="WARNING") as logs:
            sdk.capture_message.side_effect = RuntimeError("sentry down")
            observability.sentry_capture_sheet_over_cell_limit(
                4242, "discovery")

        self.assertTrue(any(
            "RuntimeError" in line for line in logs.output))

    def test_no_event_without_a_dsn(self):
        with mock.patch.object(observability, "SENTRY_DSN", None), \
                mock.patch.object(observability, "sentry_sdk") as sdk:
            observability.sentry_capture_sheet_over_cell_limit(
                4242, "fetch")

        sdk.capture_message.assert_not_called()


class StyleFetchOverCellLimitTests(unittest.TestCase):
    """The pilot colour read uses the same unpaged call, so it needs
    the same fallback or an over-limit sheet's rows lose their fill
    and font colours."""

    SHEET_ID = 4242
    MAPS = {4242: {"CU": 12, "Foreman Notes": 18}}
    YELLOW = ",,,,,,,,,21,,,,,,,"

    def setUp(self):
        fn.reset_state()
        fn.set_state(fn.FnState(
            scope="pilot", pilot_wrs=frozenset({"90003"})))

    def tearDown(self):
        fn.reset_state()

    def _group(self, row_ids):
        return [
            {"Work Request #": "90003",
             "__source_sheet_id": self.SHEET_ID, "__row_id": rid}
            for rid in row_ids
        ]

    def _client(self, *, versions=None):
        # Unpaged reads hit the cell limit. Paged reads serve whole
        # pages of a 2,500-row sheet: rows 1-2000, then 2001-2500.
        calls = []

        def _get_sheet(_sheet_id, **kwargs):
            calls.append(kwargs)
            if "page" not in kwargs:
                raise _api_error(5732)
            ids = range(1, 2001) if kwargs["page"] == 1 else range(
                2001, 2501)
            rows = [
                SimpleNamespace(
                    id=rid, conditional_format=self.YELLOW,
                    format_=None, cells=[])
                for rid in ids
            ]
            version = next(versions) if versions is not None else 7
            return SimpleNamespace(
                rows=rows, version=version, total_row_count=2500)

        client = SimpleNamespace(
            Sheets=SimpleNamespace(get_sheet=_get_sheet))
        return client, calls

    def test_over_limit_sheet_keeps_its_colours(self):
        client, calls = self._client()
        rows = self._group([1, 2500])  # one row on each page

        attached = fn.attach_group_styles(client, rows, self.MAPS)

        self.assertEqual(attached, 2)
        self.assertTrue(all(fn.STYLE_KEY in row for row in rows))
        paged = [kw for kw in calls if "page" in kw]
        self.assertEqual([kw["page"] for kw in paged], [1, 2])
        self.assertTrue(all(kw["include"] == "format" for kw in paged))

    def test_one_paged_read_serves_every_chunk_and_later_group(self):
        # Paging by row-id chunk would re-read every page per chunk.
        # One read of the style columns covers the whole sheet.
        client, calls = self._client()
        first = self._group(range(1, 151))  # two chunks of row ids
        later = self._group(range(2100, 2110))

        self.assertEqual(
            fn.attach_group_styles(client, first, self.MAPS), 150)
        self.assertEqual(
            fn.attach_group_styles(client, later, self.MAPS), 10)

        self.assertEqual(sum(1 for kw in calls if "page" not in kw), 1)
        paged = [kw for kw in calls if "page" in kw]
        self.assertEqual([kw["page"] for kw in paged], [1, 2])
        self.assertTrue(all("row_ids" not in kw for kw in paged))

    def test_failed_paged_colour_read_leaves_rows_plain(self):
        # Colours are presentation only: an untrustworthy paged read
        # degrades to plain rows and never raises.
        client, _ = self._client(versions=iter(range(100)))
        rows = self._group([1, 2])

        with self.assertLogs(level="WARNING"):
            attached = fn.attach_group_styles(client, rows, self.MAPS)

        self.assertEqual(attached, 0)
        self.assertTrue(all(fn.STYLE_KEY not in row for row in rows))


if __name__ == "__main__":
    unittest.main()
