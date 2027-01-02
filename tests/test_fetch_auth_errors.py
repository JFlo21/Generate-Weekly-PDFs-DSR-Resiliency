"""Tests for the 401/403 authorization-failure diagnosis in
``pipeline.fetch`` (2026-08-05 all-sheets-403 incident).

Covers:
  * ``_is_auth_api_error`` — structured SDK attribute path, serialized
    payload fallback path, and negative cases.
  * ``get_all_source_rows`` — the all-sheets-auth-failure raise carries
    the actionable "Smartsheet authorization failure" message, while a
    zero-row run WITHOUT auth errors keeps the legacy contract (returns
    an empty list; the caller raises the generic message).
"""
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

# Ledger rule [2026-06-30 19:48]: test modules importing pipeline.*
# MUST bootstrap the repo root into sys.path themselves — there is no
# conftest.py, so relying on an alphabetically-earlier sibling's
# bootstrap breaks the documented single-file workflow
# (cd tests && python -m pytest test_fetch_auth_errors.py).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pipeline.fetch as fetch  # noqa: E402


class _StructuredApiError(Exception):
    """Mimic the smartsheet SDK ApiError shape: exc.error.result.status_code."""

    def __init__(self, status_code):
        super().__init__("api error")
        result = mock.Mock()
        result.status_code = status_code
        error = mock.Mock()
        error.result = result
        self.error = error


# Serialized shape the SDK's ApiError stringifies to (matches the
# 2026-08-05 production log lines verbatim).
_SERIALIZED_403 = (
    '{"result": {"code": 0, "errorCode": 0, "name": "ApiError", '
    '"recommendation": "Do not retry without fixing the problem. ", '
    '"shouldRetry": false, "statusCode": 403}}'
)


class TestIsAuthApiError(unittest.TestCase):
    def test_structured_403_detected(self):
        self.assertTrue(fetch._is_auth_api_error(_StructuredApiError(403)))

    def test_structured_401_detected(self):
        self.assertTrue(fetch._is_auth_api_error(_StructuredApiError(401)))

    def test_structured_500_not_auth(self):
        self.assertFalse(fetch._is_auth_api_error(_StructuredApiError(500)))

    def test_serialized_403_payload_detected(self):
        self.assertTrue(fetch._is_auth_api_error(Exception(_SERIALIZED_403)))

    def test_plain_exception_not_auth(self):
        self.assertFalse(fetch._is_auth_api_error(Exception("boom")))


class TestGetAllSourceRowsAuthFailure(unittest.TestCase):
    SOURCES = [
        {'id': 111, 'name': 'Sheet A', 'column_mapping': {'Work Request #': 1}},
        {'id': 222, 'name': 'Sheet B', 'column_mapping': {'Work Request #': 1}},
    ]

    def test_all_sheets_403_raises_authorization_failure(self):
        # Every sheet fetch dies with the serialized 403 ApiError (the
        # 2026-08-05 incident shape). Zero rows + all-auth-failure must
        # raise the actionable diagnosis, not return an empty list that
        # the caller turns into "No valid data rows found".
        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry',
            side_effect=Exception(_SERIALIZED_403),
        ):
            with self.assertRaises(Exception) as ctx:
                fetch.get_all_source_rows(mock.Mock(), self.SOURCES)
        msg = str(ctx.exception)
        self.assertIn('Smartsheet authorization failure', msg)
        self.assertIn('all 2', msg)
        self.assertIn('SMARTSHEET_API_TOKEN', msg)

    def test_duplicate_source_ids_still_raise_on_total_auth_failure(self):
        # Codex review (PR #297): discovery can seed duplicate sheet
        # IDs. The raise condition compares DISTINCT failed IDs against
        # DISTINCT source IDs — with a naive len(source_sheets)
        # denominator, an every-sheet-403 run with one duplicated entry
        # would slip into the partial branch and lose the diagnosis.
        sources_with_dupe = [
            {'id': 111, 'name': 'Sheet A', 'column_mapping': {'Work Request #': 1}},
            {'id': 111, 'name': 'Sheet A (dupe)', 'column_mapping': {'Work Request #': 1}},
            {'id': 222, 'name': 'Sheet B', 'column_mapping': {'Work Request #': 1}},
        ]
        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry',
            side_effect=Exception(_SERIALIZED_403),
        ):
            with self.assertRaises(Exception) as ctx:
                fetch.get_all_source_rows(mock.Mock(), sources_with_dupe)
        msg = str(ctx.exception)
        self.assertIn('Smartsheet authorization failure', msg)
        self.assertIn('all 2', msg)  # 2 distinct sheet IDs, not 3 entries

    def test_non_auth_failures_keep_legacy_empty_return(self):
        # Non-auth per-sheet failures (e.g. transient 500s) preserve the
        # legacy contract: swallow per sheet, return [] — the caller
        # owns the generic zero-rows raise.
        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry',
            side_effect=Exception("server exploded"),
        ):
            result = fetch.get_all_source_rows(mock.Mock(), self.SOURCES)
        self.assertEqual(result, [])

    def test_partial_auth_failure_logs_aggregate_summary_without_raise(self):
        # One sheet 403s, the other dies with a non-auth error: not an
        # all-sheets authorization failure, so no raise — but the
        # aggregate 🔐 summary MUST still emit (Copilot review, PR #297)
        # so a partial authorization loss is not buried in scattered
        # per-sheet error lines.
        def _per_sheet(_fn, sheet_id, **_kwargs):
            if sheet_id == 111:
                raise Exception(_SERIALIZED_403)
            raise Exception("server exploded")

        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_per_sheet,
        ):
            with self.assertLogs(level='ERROR') as logs:
                result = fetch.get_all_source_rows(mock.Mock(), self.SOURCES)
        self.assertEqual(result, [])
        self.assertTrue(
            any('1 of 2 source sheets failed with 401/403' in line
                for line in logs.output),
            f"aggregate auth summary missing from: {logs.output}",
        )

    def _first_403_then(
        self, auth_sheets: set[int], second: Exception | None,
    ) -> tuple[Any, str]:
        """``auth_sheets`` answer 403, then ``second``; rest are empty."""
        seen: set[int] = set()

        def _per_sheet(_fn: Any, sheet_id: int, **_kwargs: Any) -> Any:
            if sheet_id in auth_sheets:
                if sheet_id not in seen:
                    seen.add(sheet_id)
                    raise RuntimeError(_SERIALIZED_403)
                if second is not None:
                    raise second
            return mock.Mock(version=7, rows=[])

        outcome: Any = None
        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_per_sheet,
        ), self.assertLogs(level='INFO') as logs:
            try:
                outcome = fetch.get_all_source_rows(
                    mock.Mock(), self.SOURCES)
            except Exception as exc:  # noqa: BLE001
                outcome = exc
        return outcome, '\n'.join(logs.output)

    def test_all_sheets_403_then_another_error_keeps_the_diagnosis(
        self,
    ) -> None:
        # Graphify, PR #468: the second try rebuilds the failure lists, so
        # a different error there must not hide the authorization failure.
        outcome, _ = self._first_403_then(
            {111, 222}, RuntimeError('server exploded'))
        self.assertIsInstance(outcome, Exception)
        self.assertIn('Smartsheet authorization failure', str(outcome))
        self.assertIn('all 2', str(outcome))

    def test_one_sheet_403_then_another_error_is_in_the_summary(
        self,
    ) -> None:
        outcome, text = self._first_403_then(
            {111}, RuntimeError('server exploded'))
        self.assertEqual(outcome, [])
        self.assertIn('1 of 2 source sheets failed with 401/403', text)

    def test_sheet_that_recovers_from_403_is_not_reported(self) -> None:
        outcome, text = self._first_403_then({111, 222}, None)
        self.assertEqual(outcome, [])
        self.assertNotIn('source sheets failed with 401/403', text)


class _RowsThatRaiseMidway:
    """Iterable standing in for ``Sheet.rows``: yields one row, then
    raises -- the shape of a mid-sheet processing failure that leaves
    ``_fetch_and_process_sheet`` with a PARTIAL ``sheet_rows`` list."""

    def __init__(self, first_row):
        self._first_row = first_row

    def __len__(self):
        return 2

    def __iter__(self):
        yield self._first_row
        raise RuntimeError("row processing exploded midway")


class TestGetAllSourceRowsFailedSheetSignal(unittest.TestCase):
    """Greptile P1 on PR #353: a sheet whose full read did not complete
    cleanly must be reported via ``get_last_full_read_failed_sheet_ids``
    so the weekly deep run's deletion reconciliation never treats a
    partial live row-id set as a complete read."""

    SOURCES = [
        {'id': 111, 'name': 'Sheet A', 'column_mapping': {'Work Request #': 1}},
        {'id': 222, 'name': 'Sheet B', 'column_mapping': {'Work Request #': 1}},
    ]

    def test_mid_sheet_exception_records_failed_sheet_id(self):
        def _per_sheet(_fn, sheet_id, **_kwargs):
            sheet = mock.Mock()
            sheet.version = 7
            if sheet_id == 111:
                first_row = mock.Mock(id=1, modified_at=None, cells=[])
                sheet.rows = _RowsThatRaiseMidway(first_row)
            else:
                sheet.rows = []
            return sheet

        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_per_sheet,
        ):
            fetch.get_all_source_rows(mock.Mock(), self.SOURCES)

        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), {111})

    def test_sheet_access_exception_records_failed_sheet_id(self):
        def _per_sheet(_fn, sheet_id, **_kwargs):
            if sheet_id == 222:
                raise Exception("server exploded")
            sheet = mock.Mock()
            sheet.version = 7
            sheet.rows = []
            return sheet

        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_per_sheet,
        ):
            fetch.get_all_source_rows(mock.Mock(), self.SOURCES)

        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), {222})

    def test_clean_read_resets_failed_sheet_ids_between_calls(self):
        def _boom(_fn, sheet_id, **_kwargs):
            raise Exception("server exploded")

        def _clean(_fn, sheet_id, **_kwargs):
            sheet = mock.Mock()
            sheet.version = 7
            sheet.rows = []
            return sheet

        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_boom,
        ):
            fetch.get_all_source_rows(mock.Mock(), self.SOURCES)
        self.assertEqual(
            fetch.get_last_full_read_failed_sheet_ids(), {111, 222},
        )
        with mock.patch.object(
            fetch, 'smartsheet_call_with_retry', side_effect=_clean,
        ):
            fetch.get_all_source_rows(mock.Mock(), self.SOURCES)
        self.assertEqual(fetch.get_last_full_read_failed_sheet_ids(), set())


if __name__ == '__main__':
    unittest.main()
