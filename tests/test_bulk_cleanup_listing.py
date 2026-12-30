"""Attachment cleanup reads one bulk listing per sheet, not one per row.

The end-of-run cleanup made one ``list_row_attachments`` call for every
target-sheet row on every run, and the reset purge did the same. Both now
use the sheet-level listing and fall back to the per-row lookup when it
fails. Offline: fake clients, fictional WR numbers only.
"""
from __future__ import annotations

import datetime
import itertools
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

_TESTS = Path(__file__).resolve().parent
for _p in (str(_TESTS.parent), str(_TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import generate_weekly_pdfs as gwp  # noqa: E402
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

        seen = self._drive(rate=0.0, base=0.0, fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"side_effect": make}),
        ))
        self.assertIsInstance(made[0], RateLimitAwareBackoff)
        self.assertTrue(any(
            "rate limits (429) during uploads: 2" in m
            for m in seen["logs"]))


if __name__ == "__main__":
    unittest.main()
