"""A failed session must fail the job (2026-12 silent-outage incident).

From 2026-12-16 to 2026-12-21 every weekly-excel run aborted in
discovery (one source sheet over Smartsheet's 500,000-cell limit, the
INC-05 fail-closed guard) yet exited 0, so GitHub Actions showed 29
green runs while no report regenerated. ``main()``'s general
``except Exception`` handler recorded the failure (log, Sentry,
``run_ledger``) but never raised, so the process exit code was 0.

These tests pin the fix: a session-level failure ends in
``SystemExit`` with a non-zero code, after the failure bookkeeping.
"""

from __future__ import annotations

import ast
import inspect
import unittest
from unittest import mock

import generate_weekly_pdfs
import pipeline.foreman_notes as _fn_mod
import pipeline.orchestrate as _orchestrate

_GUARD_MESSAGE = (
    "Source-sheet validation failed for 1 sheet(s) after retries: "
    "[1111] — aborting instead of continuing with incomplete billing "
    "input (INC-05 fail-closed guard)."
)


def _main_outer_try() -> ast.Try:
    """Return main()'s outer try (the one that calls discovery)."""
    tree = ast.parse(inspect.getsource(_orchestrate))
    main = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == 'main'
    )
    for node in ast.walk(main):
        if not isinstance(node, ast.Try):
            continue
        handled = [
            ast.unparse(h.type) if h.type else '' for h in node.handlers
        ]
        if 'FileNotFoundError' in handled and 'Exception' in handled:
            return node
    raise AssertionError("main() outer try not found")


class SessionFailureHandlerShapeTests(unittest.TestCase):
    """Both session-failure handlers end by failing the process."""

    def _handler(self, name: str) -> ast.ExceptHandler:
        outer = _main_outer_try()
        return next(
            h for h in outer.handlers
            if h.type is not None and ast.unparse(h.type) == name
        )

    def test_general_exception_handler_ends_in_system_exit(self):
        handler = self._handler('Exception')
        self.assertIsInstance(handler.body[-1], ast.Raise)
        self.assertIn('SystemExit(1)', ast.unparse(handler.body[-1]))

    def test_file_not_found_handler_ends_in_system_exit(self):
        handler = self._handler('FileNotFoundError')
        self.assertIsInstance(handler.body[-1], ast.Raise)
        self.assertIn('SystemExit(1)', ast.unparse(handler.body[-1]))


class SessionFailureExitCodeTests(unittest.TestCase):
    """main() exits non-zero when the session itself fails."""

    def _run_main(self, discover_error: BaseException):
        writer = mock.Mock()
        writer.resolve_run_id.return_value = 'run-exit-1'
        patches = [
            mock.patch.object(_orchestrate, '_mem_writer', writer),
            mock.patch.object(
                _orchestrate, 'RUN_MEMORY_WRITE_ENABLED', True),
            mock.patch.object(_orchestrate, 'API_TOKEN', 'not-a-token'),
            mock.patch.object(_orchestrate, 'smartsheet'),
            mock.patch.object(
                _orchestrate, 'discover_source_sheets',
                side_effect=discover_error),
            mock.patch.object(_orchestrate, 'sentry_capture_with_context'),
            mock.patch.object(
                _orchestrate, '_sentry_cron_checkin_start',
                return_value='checkin-1'),
            mock.patch.object(_orchestrate, 'capture_checkin'),
            mock.patch.object(_orchestrate, 'sentry_sdk'),
            mock.patch.object(_fn_mod, 'initialize'),
            mock.patch.object(generate_weekly_pdfs, 'TEST_MODE', False),
            mock.patch.object(generate_weekly_pdfs, 'SENTRY_DSN', None),
            mock.patch.object(
                generate_weekly_pdfs, '_billing_audit_writer'),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        with self.assertLogs(level='ERROR') as logs, \
                self.assertRaises(SystemExit) as cm:
            _orchestrate.main()
        return cm.exception, logs.output, writer, mocks[7]

    def test_discovery_abort_exits_non_zero(self):
        exc, logs, _writer, _checkin = self._run_main(
            RuntimeError(_GUARD_MESSAGE))
        self.assertEqual(exc.code, 1)
        self.assertTrue(
            any('Session failed after' in line and 'INC-05' in line
                for line in logs))

    def test_failure_bookkeeping_still_runs_before_exit(self):
        _exc, _logs, writer, checkin = self._run_main(
            RuntimeError(_GUARD_MESSAGE))
        statuses = [
            call.kwargs.get('status')
            for call in writer.run_ledger_finish.call_args_list
        ]
        self.assertEqual(statuses, ['failed'])
        writer.upsert_group_state.assert_not_called()

    def test_missing_file_exits_non_zero(self):
        exc, logs, _writer, _checkin = self._run_main(
            FileNotFoundError('rates.csv'))
        self.assertEqual(exc.code, 1)
        self.assertTrue(
            any('Missing required file' in line for line in logs))

    def test_exit_does_not_chain_the_original_exception(self):
        # ``from None`` keeps the Actions log free of a second
        # traceback that could repeat row data from the first.
        exc, _logs, _writer, _checkin = self._run_main(
            RuntimeError(_GUARD_MESSAGE))
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)


if __name__ == '__main__':
    unittest.main()
