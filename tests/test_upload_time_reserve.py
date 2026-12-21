"""Time budget covers generation + uploads + the post-upload hash flush.

Incident (2026-12): a full-reset run's group loop only checked
``TIME_BUDGET_MINUTES`` at the top of each group, then queued 3,600+
uploads that ran with no deadline; Actions hard-killed the job at 180
minutes mid-upload, before the durable hash flush, so nothing was saved.

Two additive changes are pinned here:

1. Upload reserve -- the generation loop stops once
   ``elapsed + reserve >= TIME_BUDGET_MINUTES`` where
   ``reserve = UPLOAD_RESERVE_BASE_MINUTES
   + files / UPLOAD_RESERVE_FILES_PER_MINUTE`` with files =
   max(workbooks generated, upload legs) (0 when there are no files
   or the rate is <= 0).
2. Upload deadline -- no upload may START after
   ``session_start + TIME_BUDGET_MINUTES`` minus a hash-save allowance
   (queued legs) and a publish allowance (max(generated, legs) beyond
   the 8-minute cushion credit); such a task returns
   ``'deferred'`` without any Smartsheet call. A deferred group's hash is
   withheld WITHOUT the ``'withheld:'`` sentinel (that stays 'error'-only).

``UPLOAD_RESERVE_FILES_PER_MINUTE=0`` restores the legacy behaviour.
Everything is offline: a mocked Smartsheet client and mocked Supabase
writers; fictional WR numbers only.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import copy
import datetime
import os
import subprocess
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

import sentry_sdk  # noqa: E402

import _foreman_notes_golden as golden  # noqa: E402
import generate_weekly_pdfs as gwp  # noqa: E402
from pipeline import config  # noqa: E402
from pipeline import foreman_notes as fn  # noqa: E402
from pipeline import upload as upload_mod  # noqa: E402

WR_A = "90101"
WR_B = "90102"
SOURCE_SHEET = 7101


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class UploadReserveMinutesTests(unittest.TestCase):
    def test_zero_queued_is_zero(self) -> None:
        self.assertEqual(upload_mod.upload_reserve_minutes(0, 50.0, 3.0),
                         0.0)

    def test_rate_zero_disables(self) -> None:
        self.assertEqual(
            upload_mod.upload_reserve_minutes(3000, 0.0, 3.0), 0.0)

    def test_negative_rate_disables(self) -> None:
        self.assertEqual(
            upload_mod.upload_reserve_minutes(3000, -5.0, 3.0), 0.0)

    def test_arithmetic(self) -> None:
        self.assertAlmostEqual(
            upload_mod.upload_reserve_minutes(250, 50.0, 3.0), 8.0)
        self.assertAlmostEqual(
            upload_mod.upload_reserve_minutes(3000, 50.0, 3.0), 63.0)

    def test_negative_base_is_floored_at_zero(self) -> None:
        self.assertAlmostEqual(
            upload_mod.upload_reserve_minutes(50, 50.0, -3.0), 1.0)


class ReserveFileCountTests(unittest.TestCase):
    def test_generated_without_upload_tasks_still_counts(self) -> None:
        self.assertEqual(upload_mod.reserve_file_count(3, 0), 3)

    def test_reduced_sub_legs_exceed_workbooks(self) -> None:
        self.assertEqual(upload_mod.reserve_file_count(2, 4), 4)

    def test_nothing_and_negatives_are_zero(self) -> None:
        self.assertEqual(upload_mod.reserve_file_count(0, 0), 0)
        self.assertEqual(upload_mod.reserve_file_count(-1, -2), 0)


class GenerationBudgetStopReasonTests(unittest.TestCase):
    def test_continue_with_room(self) -> None:
        self.assertIsNone(
            upload_mod.generation_budget_stop_reason(10.0, 165, 5.0))

    def test_raw_budget_reached(self) -> None:
        self.assertEqual(
            upload_mod.generation_budget_stop_reason(165.0, 165, 0.0),
            "budget")
        self.assertEqual(
            upload_mod.generation_budget_stop_reason(170.0, 165, 5.0),
            "budget")

    def test_reserve_reached(self) -> None:
        self.assertEqual(
            upload_mod.generation_budget_stop_reason(160.0, 165, 5.0),
            "reserve")

    def test_just_below_reserve_continues(self) -> None:
        self.assertIsNone(
            upload_mod.generation_budget_stop_reason(159.0, 165, 5.0))

    def test_zero_reserve_is_legacy(self) -> None:
        self.assertIsNone(
            upload_mod.generation_budget_stop_reason(164.9, 165, 0.0))


class UploadDeadlineTests(unittest.TestCase):
    START = datetime.datetime(2026, 12, 21, 8, 0, 0)

    def _dl(self, queued: Any, publish: Any) -> Any:
        return upload_mod.upload_deadline(
            self.START, 165, True, 50.0, queued, publish)

    def _min(self, minutes: float) -> datetime.datetime:
        return self.START + datetime.timedelta(minutes=minutes)

    def test_disabled_without_budget(self) -> None:
        self.assertIsNone(
            upload_mod.upload_deadline(self.START, 0, True, 50.0, 10, 10))

    def test_disabled_outside_actions(self) -> None:
        self.assertIsNone(upload_mod.upload_deadline(
            self.START, 165, False, 50.0, 10, 10))

    def test_disabled_with_rate_zero(self) -> None:
        self.assertIsNone(
            upload_mod.upload_deadline(self.START, 165, True, 0.0, 10, 10))
        # Rate 0 stays the single rollback switch even for huge runs.
        self.assertIsNone(upload_mod.upload_deadline(
            self.START, 165, True, 0.0, 5000, 5000))

    def test_zero_queued_is_exactly_the_budget(self) -> None:
        self.assertEqual(self._dl(0, 0), self._min(165))

    def test_queued_files_take_a_hash_save_allowance(self) -> None:
        self.assertEqual(upload_mod.HASH_SAVE_SECONDS_PER_FILE, 0.25)
        # 2,400 files x 0.25 s = 600 s = 10 minutes earlier; 900
        # publish files stay under the cushion credit (term 0).
        self.assertEqual(self._dl(2400, 900), self._min(155))
        self.assertEqual(
            self._dl(3, 3),
            self.START + datetime.timedelta(minutes=165, seconds=-0.75))

    def test_base_reserve_is_not_subtracted(self) -> None:
        # One file: the deadline stays within a second of the budget.
        deadline = self._dl(1, 1)
        assert deadline is not None
        budget_end = self._min(165)
        self.assertLess(budget_end - deadline, datetime.timedelta(seconds=1))

    def test_bad_queued_counts_mean_zero(self) -> None:
        budget_end = self._min(165)
        for bad in (-5, None, "many", float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(self._dl(bad, 0), budget_end)

    def test_publish_constants(self) -> None:
        self.assertEqual(upload_mod.PUBLISH_SECONDS_PER_FILE, 0.5)
        self.assertEqual(upload_mod.PUBLISH_CUSHION_CREDIT_MINUTES, 8.0)

    def test_publish_term_zero_below_cushion_credit(self) -> None:
        # 960 files x 0.5 s = 8.0 min = the credit: term is exactly 0,
        # so the deadline is the hash-only deadline of earlier rounds.
        for publish in (0, 1, 500, 959, 960):
            with self.subTest(publish=publish):
                self.assertEqual(
                    self._dl(100, publish),
                    self._dl(100, 0))
        self.assertLess(self._dl(100, 961), self._dl(100, 960))

    def test_sanity_numbers(self) -> None:
        # 1,200 / 1,200: hash 5.0 min, publish 10.0 - 8.0 = 2.0.
        self.assertEqual(self._dl(1200, 1200), self._min(158))
        # 3,400 / 3,400: hash 850 s, publish 1,700 s - 480 s = 1,220 s.
        self.assertEqual(
            self._dl(3400, 3400),
            self.START + datetime.timedelta(
                minutes=165, seconds=-(850 + 1220)))

    def test_publish_files_beyond_queued_count(self) -> None:
        # Workbooks generated without an upload task are still
        # published: 2,000 publish files with only 10 queued legs.
        # hash 2.5 s; publish 1,000 s - 480 s = 520 s.
        self.assertEqual(
            self._dl(10, 2000),
            self.START + datetime.timedelta(
                minutes=165, seconds=-(2.5 + 520)))

    def test_bad_publish_counts_mean_zero(self) -> None:
        for bad in (-5, None, "many", float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(self._dl(100, bad), self._dl(100, 0))

    def test_more_publish_files_never_move_the_deadline_later(self) -> None:
        last = self._dl(500, 0)
        for publish in range(0, 6001, 37):
            current = self._dl(500, publish)
            self.assertLessEqual(current, last)
            last = current

    def test_passed(self) -> None:
        deadline = self.START + datetime.timedelta(minutes=165)
        self.assertFalse(upload_mod.upload_deadline_passed(
            deadline - datetime.timedelta(seconds=1), deadline))
        self.assertTrue(
            upload_mod.upload_deadline_passed(deadline, deadline))
        self.assertFalse(
            upload_mod.upload_deadline_passed(deadline, None))


class ReserveConfigParsingTests(unittest.TestCase):
    def test_parser_defaults_and_rejects_bad_values(self) -> None:
        parse = config._parse_nonneg_float
        for raw in (None, "", "  ", "abc", "-1", "inf", "nan", "-inf"):
            with self.subTest(raw=raw):
                self.assertEqual(parse(raw, 50.0, "X"), 50.0)
        self.assertEqual(parse("0", 50.0, "X"), 0.0)
        self.assertEqual(parse(" 90.5 ", 50.0, "X"), 90.5)

    def test_module_defaults(self) -> None:
        code = (
            "import pipeline.config as c;"
            "print(c.UPLOAD_RESERVE_FILES_PER_MINUTE,"
            " c.UPLOAD_RESERVE_BASE_MINUTES)"
        )
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("UPLOAD_RESERVE_")
        }
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=_REPO_ROOT, env=env,
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(out, ["50.0", "3.0"])

    def test_bad_env_values_do_not_crash_import(self) -> None:
        code = (
            "import pipeline.config as c;"
            "print(c.UPLOAD_RESERVE_FILES_PER_MINUTE,"
            " c.UPLOAD_RESERVE_BASE_MINUTES)"
        )
        env = dict(os.environ)
        env["UPLOAD_RESERVE_FILES_PER_MINUTE"] = "fast"
        env["UPLOAD_RESERVE_BASE_MINUTES"] = "-3"
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=_REPO_ROOT, env=env,
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(out, ["50.0", "3.0"])

    def test_zero_rate_is_honoured(self) -> None:
        code = (
            "import pipeline.config as c;"
            "print(c.UPLOAD_RESERVE_FILES_PER_MINUTE)"
        )
        env = dict(os.environ)
        env["UPLOAD_RESERVE_FILES_PER_MINUTE"] = "0"
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=_REPO_ROOT, env=env,
            capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(out, ["0.0"])


# ---------------------------------------------------------------------------
# Between-phases audit: the shadow parity phase runs after the group loop
# and BEFORE the upload phase, so its budget guard is net of the reserve.
# ---------------------------------------------------------------------------

class ShadowParityReserveTests(unittest.TestCase):
    def _reads(self, reserve: float | None) -> tuple[dict, mock.Mock]:
        from pipeline import parity

        fetch = mock.Mock(return_value={"rows": [], "status": "ok"})
        kwargs: dict[str, Any] = dict(
            client=object(), source_sheets=[{"id": 1}], watermarks={},
            changed_row_ids_by_sheet={},
            session_start=datetime.datetime.now(),
            fetch_sheet_delta_fn=fetch,
            compute_rows_modified_since_fn=lambda *a: "",
            safety_window_minutes=5, max_minutes=10, rpc_timeout_sec=5.0,
            generation_headroom_min=2, time_budget_minutes=165,
            github_actions_mode=True, parallel_workers=1,
        )
        if reserve is not None:
            kwargs["reserve_minutes"] = reserve
        return parity.run_shadow_delta_reads(**kwargs), fetch

    def test_reserve_consumes_the_remaining_budget(self) -> None:
        result, fetch = self._reads(160.0)
        self.assertEqual(result["read_verdict"], "skipped")
        self.assertTrue(
            result["reason"].startswith("insufficient_session_budget"))
        fetch.assert_not_called()

    def test_default_reserve_is_legacy(self) -> None:
        result, fetch = self._reads(None)
        self.assertFalse(
            str(result["reason"]).startswith("insufficient_session_budget"))
        fetch.assert_called()

    def test_orchestrate_shadow_guard_is_net_of_reserve(self) -> None:
        import inspect

        from pipeline import orchestrate as orch

        src = inspect.getsource(orch.main)
        self.assertRegex(
            src,
            r"TIME_BUDGET_MINUTES - _shadow_elapsed_min\s*\n"
            r"\s*- _shadow_reserve_min",
        )
        self.assertIn("reserve_minutes=_shadow_reserve_min", src)


# ---------------------------------------------------------------------------
# Behavioural: drive the real orchestrate.main()
# ---------------------------------------------------------------------------

def _group(wr: str) -> list[dict[str, Any]]:
    rows = copy.deepcopy(golden._rows())
    for n, row in enumerate(rows, start=1):
        row["Work Request #"] = wr
        row["__source_sheet_id"] = SOURCE_SHEET
        row["__row_id"] = int(wr) * 10 + n
    return rows


class _MainDriver(unittest.TestCase):
    """Run ``orchestrate.main()`` over two groups (WR_A, WR_B), one
    upload task each, with a mocked client and mocked writers."""

    def setUp(self) -> None:
        fn.reset_state()
        self.addCleanup(fn.reset_state)
        patcher = mock.patch.object(config, "TEST_MODE", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _drive(
        self, *, rate: float, base: float, extra: tuple = (),
        fakes_extra: tuple = (), legs: int = 1,
        legs_by_wr: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        from pipeline import orchestrate as orch

        seen: dict[str, Any] = {
            "excel": [], "delete": [], "hashes": {},
            "group_upload_ok": None, "corr_kwargs": None,
            "gk": {}, "task_order": [], "debt_upload_ok": None,
        }
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        xlsx = Path(tmp.name) / "x.xlsx"
        xlsx.write_bytes(b"not-really-a-workbook")

        def excel(group_key: str, group_rows: list, *a: Any,
                  **k: Any) -> tuple:
            seen["excel"].append(str(group_rows[0]["Work Request #"]))
            return (str(xlsx), "x.xlsx", [], "", [])

        def tasks(**k: Any) -> list[dict[str, Any]]:
            seen["hashes"][k["wr_num"]] = k["data_hash"]
            seen["gk"][k["wr_num"]] = k["group_key"]
            seen["task_order"].append(k["wr_num"])
            # legs=2 mimics a reduced_sub fan-out (TARGET + PPP sheet).
            n = (legs_by_wr or {}).get(k["wr_num"], legs)
            return [{
                "group_key": k["group_key"], "target_row": NS(id=1),
                "target_sheet_id": leg, "wr_num": k["wr_num"],
                "week_raw": k["week_raw"], "data_hash": k["data_hash"],
                "variant": k["variant"], "identifier": "",
                "file_identifier": "", "filename": "x.xlsx",
                "excel_path": str(xlsx),
            } for leg in range(1, n + 1)]

        def delete(client: Any, sid: Any, row: Any, wr: Any,
                   *a: Any, **k: Any) -> tuple:
            seen["delete"].append(str(wr))
            return 0, False

        def flush(deferred: list, group_upload_ok: dict, *a: Any,
                  **k: Any) -> tuple:
            seen["group_upload_ok"] = dict(group_upload_ok)
            return [], 0

        def corr(*a: Any, **k: Any) -> int:
            seen["corr_kwargs"] = dict(k)
            return 0

        real_debt = orch._regen_debt_finish_kwargs

        def debt(**k: Any) -> dict[str, Any]:
            seen["debt_upload_ok"] = dict(k["upload_ok"])
            return real_debt(**k)

        executor = concurrent.futures.ThreadPoolExecutor(2)
        self.addCleanup(executor.shutdown)
        writer = mock.MagicMock()
        writer.any_flag_enabled.return_value = False
        writer.lookup_group_hash.return_value = None
        writer.get_freeze_row_executor.return_value = executor
        client = mock.MagicMock()
        self.writer, self.client = writer, client
        values = (
            (orch, "API_TOKEN", "fake-token"), (gwp, "TEST_MODE", False),
            (gwp, "SENTRY_DSN", None),
            (gwp, "BILLING_AUDIT_AVAILABLE", True),
            (gwp, "_billing_audit_writer", writer),
            (orch, "RUN_MEMORY_WRITE_ENABLED", True),
            (orch, "SUPABASE_HASH_STORE_WRITE_ENABLED", True),
            (orch, "SKIP_UPLOAD", False),
            (orch, "PARALLEL_WORKERS", 1),
            (orch, "_mem_writer", mock.MagicMock()),
            (orch, "TIME_BUDGET_MINUTES", 165),
            (orch, "GITHUB_ACTIONS_MODE", True),
            (orch, "UPLOAD_RESERVE_FILES_PER_MINUTE", rate),
            (orch, "UPLOAD_RESERVE_BASE_MINUTES", base),
        ) + tuple(extra)
        rows = _group(WR_A) + _group(WR_B)
        fakes = (
            (orch, "_sentry_cron_checkin_start", {"return_value": None}),
            (orch.smartsheet, "Smartsheet", {"return_value": client}),
            (orch, "discover_source_sheets", {"return_value": [
                {"id": SOURCE_SHEET, "name": "S", "column_mapping": {}}]}),
            (orch, "get_all_source_rows", {"return_value": rows}),
            (orch, "generate_excel", {"side_effect": excel}),
            (orch, "_build_upload_tasks_for_group", {"side_effect": tasks}),
            (orch, "delete_old_excel_attachments", {"side_effect": delete}),
            (orch, "_build_group_state_flush", {"side_effect": flush}),
            (orch, "_remove_empty_displaced_attachments",
             {"side_effect": corr}),
            (orch, "_regen_debt_finish_kwargs", {"side_effect": debt}),
        ) + tuple(fakes_extra)
        with contextlib.ExitStack() as stack:
            out = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(golden.pinned_env(output_folder=out))
            for module, name, value in values:
                stack.enter_context(mock.patch.object(module, name, value))
            for module, name, kw in fakes:
                stack.enter_context(mock.patch.object(module, name, **kw))
            stack.enter_context(sentry_sdk.isolation_scope())
            with self.assertLogs(level="INFO") as cm:
                orch.main()
        seen["logs"] = [r.getMessage() for r in cm.records]
        return seen

    def _hash_upserts(self) -> list[tuple]:
        return [c.args for c in self.writer.upsert_group_hash.call_args_list]

    def _attach_calls(self) -> int:
        return self.client.Attachments.attach_file_to_row.call_count


class GenerationReserveStopTests(_MainDriver):
    def test_reserve_stops_generation_and_logs_reserve(self) -> None:
        # One queued upload with a 165-minute base reserve leaves no room
        # for a second group inside the 165-minute budget.
        seen = self._drive(rate=50.0, base=165.0)
        self.assertEqual(len(seen["excel"]), 1)
        stop = [m for m in seen["logs"] if "Time budget exhausted" in m]
        self.assertEqual(len(stop), 1)
        self.assertIn("upload reserve", stop[0])
        self.assertIn("1 file(s) to publish", stop[0])
        # The one generated group is still uploaded (deadline not hit).
        self.assertEqual(self._attach_calls(), 1)
        self.assertEqual(len(self._hash_upserts()), 1)

    def test_generated_files_without_upload_tasks_count(self) -> None:
        # No-target-row gate failing open: workbooks are generated but
        # no upload task is queued. The workflow still publishes them,
        # so the reserve must count them and stop the loop.
        seen = self._drive(rate=50.0, base=165.0, legs=0)
        self.assertEqual(len(seen["excel"]), 1)
        stop = [m for m in seen["logs"] if "Time budget exhausted" in m]
        self.assertEqual(len(stop), 1)
        self.assertIn("upload reserve", stop[0])
        self.assertIn("1 file(s) to publish", stop[0])
        self.assertEqual(self._attach_calls(), 0)

    def test_rate_zero_is_legacy_no_reserve_stop(self) -> None:
        seen = self._drive(rate=0.0, base=165.0)
        self.assertEqual(sorted(seen["excel"]), [WR_A, WR_B])
        self.assertFalse(
            [m for m in seen["logs"] if "Time budget exhausted" in m])
        self.assertEqual(self._attach_calls(), 2)


class UploadDeadlineBehaviourTests(_MainDriver):
    def test_main_deadline_takes_hash_save_allowance(self) -> None:
        from pipeline import orchestrate as orch

        real_deadline = upload_mod.upload_deadline
        calls: list[tuple] = []
        handed: list[Any] = []

        def deadline(*a: Any) -> Any:
            out = real_deadline(*a)
            calls.append((a, out))
            return out

        def passed(now: Any, dl: Any) -> bool:
            handed.append(dl)
            return False

        self._drive(rate=50.0, base=0.0, fakes_extra=(
            (orch._upload, "upload_deadline", {"side_effect": deadline}),
            (orch._upload, "upload_deadline_passed",
             {"side_effect": passed}),
        ))
        self.assertEqual(len(calls), 1)
        (start, budget, gha, rate, queued, publish), out = calls[0]
        self.assertEqual(
            (budget, gha, rate, queued, publish), (165, True, 50.0, 2, 2))
        self.assertEqual(
            start + datetime.timedelta(minutes=165) - out,
            datetime.timedelta(
                seconds=2 * upload_mod.HASH_SAVE_SECONDS_PER_FILE))
        # The predicate in _upload_one receives exactly that deadline.
        self.assertEqual(handed, [out, out])
        self.assertEqual(self._attach_calls(), 2)

    def test_main_deadline_publish_files_count_generated(self) -> None:
        # WR_A queues one upload leg; WR_B generates a workbook with no
        # upload task. The publish step still processes both, so the
        # call site must pass max(generated, legs) = 2, not 1 or 0.
        from pipeline import orchestrate as orch

        real_deadline = upload_mod.upload_deadline
        calls: list[tuple] = []

        def deadline(*a: Any) -> Any:
            out = real_deadline(*a)
            calls.append((a, out))
            return out

        self._drive(
            rate=50.0, base=0.0, legs_by_wr={WR_B: 0},
            extra=((upload_mod, "PUBLISH_CUSHION_CREDIT_MINUTES", 0.0),),
            fakes_extra=(
                (orch._upload, "upload_deadline",
                 {"side_effect": deadline}),
            ))
        self.assertEqual(len(calls), 1)
        (start, *_rest, queued, publish), out = calls[0]
        self.assertEqual((queued, publish), (1, 2))
        # With the cushion credit zeroed the generated-only workbook
        # moves the deadline: 1 x 0.25 s hash + 2 x 0.5 s publish.
        self.assertEqual(
            start + datetime.timedelta(minutes=165) - out,
            datetime.timedelta(seconds=0.25 + 1.0))
        self.assertEqual(self._attach_calls(), 1)

    def test_past_deadline_defers_without_any_smartsheet_call(self) -> None:
        from pipeline import orchestrate as orch

        past = datetime.datetime(2000, 1, 1)
        seen = self._drive(rate=50.0, base=0.0, fakes_extra=(
            (orch._upload, "upload_deadline", {"return_value": past}),
        ))
        self.assertEqual(sorted(seen["excel"]), [WR_A, WR_B])
        self.assertEqual(seen["delete"], [])
        self.assertEqual(self._attach_calls(), 0)
        # Hash withheld for both, and NO 'withheld:' sentinel written.
        self.assertEqual(self._hash_upserts(), [])
        self.assertEqual(
            set(seen["group_upload_ok"].values()), {False})
        deferred = [m for m in seen["logs"] if "deferred" in m]
        self.assertTrue(any("2 upload(s) deferred" in m for m in deferred))
        # Downstream cleanup sees the budget flag and holds.
        self.assertTrue(seen["corr_kwargs"]["time_budget_exceeded"])

    def test_mixed_uploaded_hash_flushed_deferred_withheld(self) -> None:
        from pipeline import orchestrate as orch

        seen = self._drive(rate=50.0, base=0.0, fakes_extra=(
            (orch._upload, "upload_deadline_passed",
             {"side_effect": [False, True]}),
        ))
        self.assertEqual(len(seen["delete"]), 1)
        uploaded_wr = seen["delete"][0]
        self.assertEqual(self._attach_calls(), 1)
        upserts = self._hash_upserts()
        self.assertEqual(len(upserts), 1)
        self.assertEqual(upserts[0][0], uploaded_wr)
        self.assertEqual(upserts[0][4], seen["hashes"][uploaded_wr])
        self.assertFalse(
            any(str(a[4]).startswith("withheld:") for a in upserts))
        self.assertEqual(
            sorted(seen["group_upload_ok"].values()), [False, True])
        self.assertTrue(
            any("1 upload(s) deferred" in m for m in seen["logs"]))
        self.assertTrue(seen["corr_kwargs"]["time_budget_exceeded"])

    def test_rate_zero_never_consults_the_deadline(self) -> None:
        from pipeline import orchestrate as orch

        passed = mock.MagicMock(return_value=True)
        seen = self._drive(rate=0.0, base=0.0, fakes_extra=(
            (orch._upload, "upload_deadline_passed",
             {"new": passed}),
        ))
        passed.assert_not_called()
        self.assertEqual(sorted(seen["delete"]), [WR_A, WR_B])
        self.assertEqual(self._attach_calls(), 2)
        self.assertEqual(len(self._hash_upserts()), 2)
        self.assertFalse(
            [m for m in seen["logs"] if "upload(s) deferred" in m])
        self.assertFalse(seen["corr_kwargs"]["time_budget_exceeded"])


    def test_deferred_group_is_not_settled_downstream(self) -> None:
        from pipeline import orchestrate as orch

        seen = self._drive(rate=50.0, base=0.0, fakes_extra=(
            (orch._upload, "upload_deadline_passed",
             {"side_effect": [False, True]}),
        ))
        uploaded_wr = seen["delete"][0]
        deferred_wr = ({WR_A, WR_B} - {uploaded_wr}).pop()
        up_gk, def_gk = seen["gk"][uploaded_wr], seen["gk"][deferred_wr]
        # Reporting corrections: only the uploaded group is settled.
        settled = seen["corr_kwargs"]["settled_group_keys"]
        self.assertIn(up_gk, settled)
        self.assertNotIn(def_gk, settled)
        # Regeneration debt: the deferred group is not confirmed.
        self.assertIsNotNone(seen["debt_upload_ok"])
        self.assertIs(seen["debt_upload_ok"][up_gk], True)
        self.assertIs(seen["debt_upload_ok"][def_gk], False)

    def test_reduced_sub_leg_deferred_withholds_group_hash(self) -> None:
        from pipeline import orchestrate as orch

        # Two legs per group, one worker, tasks run in order: the first
        # group's second leg is deferred, the second group uploads both.
        seen = self._drive(rate=50.0, base=0.0, legs=2, fakes_extra=(
            (orch._upload, "upload_deadline_passed",
             {"side_effect": [False, True, False, False]}),
        ))
        split_wr, full_wr = seen["task_order"]
        self.assertEqual(seen["delete"], [split_wr, full_wr, full_wr])
        self.assertEqual(self._attach_calls(), 3)
        upserts = self._hash_upserts()
        self.assertEqual([u[0] for u in upserts], [full_wr])
        self.assertFalse(
            any(str(a[4]).startswith("withheld:") for a in upserts))
        self.assertIs(
            seen["group_upload_ok"][seen["gk"][split_wr]], False)
        self.assertIs(
            seen["group_upload_ok"][seen["gk"][full_wr]], True)


class ActionsModeOffLegacyTests(_MainDriver):
    def test_outside_actions_no_reserve_and_no_deadline(self) -> None:
        from pipeline import orchestrate as orch

        passed = mock.MagicMock(return_value=True)
        # Budget set, default rate, a base large enough to stop the
        # loop if the reserve applied -- but not in GitHub Actions.
        seen = self._drive(
            rate=config.UPLOAD_RESERVE_FILES_PER_MINUTE, base=165.0,
            extra=((orch, "GITHUB_ACTIONS_MODE", False),),
            fakes_extra=(
                (orch._upload, "upload_deadline_passed", {"new": passed}),
            ),
        )
        passed.assert_not_called()
        self.assertEqual(sorted(seen["excel"]), [WR_A, WR_B])
        self.assertFalse(
            [m for m in seen["logs"] if "Time budget exhausted" in m])
        self.assertFalse(
            [m for m in seen["logs"] if "upload(s) deferred" in m])
        self.assertEqual(sorted(seen["delete"]), [WR_A, WR_B])
        self.assertEqual(self._attach_calls(), 2)
        self.assertFalse(seen["corr_kwargs"]["time_budget_exceeded"])


if __name__ == "__main__":
    unittest.main()
