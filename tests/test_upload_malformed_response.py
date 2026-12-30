"""An upload Smartsheet answered with a non-JSON 200 is not "uploaded".

The SDK returns an ``OperationErrorResult`` for that reply instead of
raising, and the upload worker used to ignore it: the file was counted as
uploaded and its change-detection hash was saved, so the next run skipped
it. Offline: mocked client and writers, fictional WR numbers only.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any
from unittest import mock

import datetime
import requests
from smartsheet.smartsheet import OperationErrorResult

_TESTS = Path(__file__).resolve().parent
for _p in (str(_TESTS.parent), str(_TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_upload_time_reserve as reserve_tests  # noqa: E402
from pipeline import retry, upload  # noqa: E402


def _malformed() -> OperationErrorResult:
    response = requests.Response()
    response.status_code = 200
    response._content = b"<html></html>"
    return OperationErrorResult("<html></html>", response)


class MalformedUploadResponseTests(reserve_tests._MainDriver):
    def _drive_with_replies(
        self, replies: Any, listing: Any = None,
    ) -> tuple[dict, mock.Mock]:
        from pipeline import orchestrate as orch

        client = mock.MagicMock()
        attach = client.Attachments.attach_file_to_row
        attach.side_effect = replies
        if listing is not None:
            client.Attachments.list_row_attachments.side_effect = (
                listing(attach))
        seen = self._drive(rate=0.0, base=0.0, fakes_extra=(
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (retry, "time", {"new": NS(sleep=mock.Mock())}),
        ))
        return seen, attach

    def test_retried_then_counted_once(self) -> None:
        ok = mock.MagicMock()
        seen, attach = self._drive_with_replies([_malformed(), ok, ok])
        self.assertEqual(attach.call_count, 3)
        self.assertEqual(
            list(seen["group_upload_ok"].values()), [True, True])
        self.assertTrue(any(
            "2 uploaded, 0 errors" in m for m in seen["logs"]))

    def test_persistent_failure_is_an_error_and_run_continues(self) -> None:
        ok = mock.MagicMock()
        seen, attach = self._drive_with_replies([_malformed()] * 4 + [ok])
        self.assertEqual(attach.call_count, 5)
        self.assertEqual(
            sorted(seen["group_upload_ok"].values()), [False, True])
        self.assertTrue(any(
            "1 uploaded, 1 errors" in m for m in seen["logs"]))
        saved = [str(a[4]) for a in self._hash_upserts()]
        failed_wr = seen["task_order"][0]
        self.assertNotIn(seen["hashes"][failed_wr], saved)

    def test_committed_upload_is_not_deleted_or_duplicated(self) -> None:
        # Greptile + Copilot review (PR #128): the row shows the file the
        # unreadable reply created, so the upload is done -- no retry that
        # would delete it (live listing) or attach it again (cache).
        def listing(attach: mock.Mock) -> Any:
            def list_row_attachments(*_args: Any, **_kwargs: Any) -> Any:
                now = datetime.datetime.now(datetime.timezone.utc)
                return NS(data=[
                    NS(id=900 + i, name=c.args[2][0], created_at=now)
                    for i, c in enumerate(attach.call_args_list)
                ])
            return list_row_attachments

        ok = mock.MagicMock()
        seen, attach = self._drive_with_replies([_malformed(), ok], listing)
        self.assertEqual(attach.call_count, 2)
        self.assertEqual(
            list(seen["group_upload_ok"].values()), [True, True])
        self.assertTrue(any(
            "2 uploaded, 0 errors" in m for m in seen["logs"]))

    def test_older_same_name_attachment_does_not_confirm(self) -> None:
        def listing(attach: mock.Mock) -> Any:
            def list_row_attachments(*_args: Any, **_kwargs: Any) -> Any:
                old = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
                return NS(data=[
                    NS(id=900 + i, name=c.args[2][0], created_at=old)
                    for i, c in enumerate(attach.call_args_list)
                ])
            return list_row_attachments

        ok = mock.MagicMock()
        seen, attach = self._drive_with_replies(
            [_malformed(), ok, ok], listing)
        self.assertEqual(attach.call_count, 3)

    def test_recent_same_name_attachment_is_not_counted_as_uploaded(
        self,
    ) -> None:
        # Graphify review (PR #128): a copy made 30s before the upload
        # (its delete failed) is not proof that the upload committed.
        def listing(attach: mock.Mock) -> Any:
            def list_row_attachments(*_args: Any, **_kwargs: Any) -> Any:
                recent = (datetime.datetime.now(datetime.timezone.utc)
                          - datetime.timedelta(seconds=30))
                return NS(data=[
                    NS(id=900 + i, name=c.args[2][0], created_at=recent)
                    for i, c in enumerate(attach.call_args_list)
                ])
            return list_row_attachments

        seen, attach = self._drive_with_replies(
            [_malformed(), mock.MagicMock()], listing)
        self.assertEqual(attach.call_count, 2)
        self.assertEqual(
            sorted(seen["group_upload_ok"].values()), [False, True])

    def test_newest_copy_is_the_confirmed_one(self) -> None:
        start = datetime.datetime(
            2026, 12, 30, 12, 0, 0, 900000, tzinfo=datetime.timezone.utc)
        second = datetime.timedelta(seconds=1)
        client = mock.Mock()
        client.Attachments.list_row_attachments.return_value = NS(data=[
            NS(id=1, name="a.xlsx", created_at=start - 30 * second),
            # Smartsheet's timestamps have no fraction of a second.
            NS(id=2, name="a.xlsx", created_at=start.replace(microsecond=0)),
            NS(id=3, name="a.xlsx", created_at=start + second),
            NS(id=4, name="b.xlsx", created_at=start + 2 * second),
        ])
        found = upload.find_committed_upload(
            client, 1, 2, "a.xlsx", started_at=start)
        self.assertEqual(found.data.id, 3)
        found = upload.find_committed_upload(
            client, 1, 2, "a.xlsx", started_at=start, known_ids=[3])
        self.assertEqual(found.data.id, 2)

    def test_unconfirmable_upload_is_an_error_without_retry(self) -> None:
        def listing(_attach: mock.Mock) -> Any:
            return ValueError("listing failed")

        ok = mock.MagicMock()
        seen, attach = self._drive_with_replies([_malformed(), ok], listing)
        self.assertEqual(attach.call_count, 2)
        self.assertEqual(
            sorted(seen["group_upload_ok"].values()), [False, True])
        self.assertTrue(any(
            "1 uploaded, 1 errors" in m for m in seen["logs"]))
