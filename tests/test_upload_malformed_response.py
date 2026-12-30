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

import requests
from smartsheet.smartsheet import OperationErrorResult

_TESTS = Path(__file__).resolve().parent
for _p in (str(_TESTS.parent), str(_TESTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import test_upload_time_reserve as reserve_tests  # noqa: E402
from pipeline import retry  # noqa: E402


def _malformed() -> OperationErrorResult:
    response = requests.Response()
    response.status_code = 200
    response._content = b"<html></html>"
    return OperationErrorResult("<html></html>", response)


class MalformedUploadResponseTests(reserve_tests._MainDriver):
    def _drive_with_replies(self, replies: Any) -> tuple[dict, mock.Mock]:
        from pipeline import orchestrate as orch

        client = mock.MagicMock()
        attach = client.Attachments.attach_file_to_row
        attach.side_effect = replies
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
