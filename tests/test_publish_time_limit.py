"""Publish-step time limit (2026-12-21).

The "Publish artifacts to Supabase" workflow step runs after the Python
pipeline has exited and takes about 0.44 s per generated workbook. With
no limit, a very large run could push the job past its
``timeout-minutes`` and get the whole job killed, skipping the later
steps. ``scripts/publish_time_limit.py`` turns the time the job has
left into a step-level ``timeout-minutes``; these tests cover that
arithmetic and pin the workflow wiring that depends on it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _ROOT / ".github" / "workflows" / "weekly-excel-generation.yml"
_SCRIPT = _ROOT / "scripts" / "publish_time_limit.py"

_spec = importlib.util.spec_from_file_location("publish_time_limit", _SCRIPT)
assert _spec is not None and _spec.loader is not None
ptl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ptl)


def _step_block(text: str, name: str) -> str:
    """Return the workflow text of the step called *name*."""
    marker = f"      - name: {name}\n"
    start = text.index(marker)
    nxt = text.find("\n      - name: ", start + len(marker))
    return text[start:] if nxt == -1 else text[start:nxt]


class PublishLimitMinutesTests(unittest.TestCase):
    """Pure arithmetic: job limit - minutes used - reserve, >= 1."""

    def test_time_left_is_job_limit_minus_used_minus_reserve(self):
        start = 1_000_000.0
        now = start + 100 * 60
        self.assertEqual(ptl.publish_limit_minutes(now, start, 180, 5), 75)

    def test_elapsed_rounds_up(self):
        start = 1_000_000.0
        now = start + 100 * 60 + 1
        self.assertEqual(ptl.publish_limit_minutes(now, start, 180, 5), 74)

    def test_never_below_one_minute(self):
        start = 1_000_000.0
        for used_min in (175, 176, 180, 500):
            with self.subTest(used_min=used_min):
                now = start + used_min * 60
                self.assertEqual(
                    ptl.publish_limit_minutes(now, start, 180, 5), 1,
                )

    def test_last_full_minute_before_the_floor(self):
        start = 1_000_000.0
        now = start + 173 * 60
        self.assertEqual(ptl.publish_limit_minutes(now, start, 180, 5), 2)

    def test_unknown_start_counts_as_no_time_used(self):
        self.assertEqual(
            ptl.publish_limit_minutes(1_000_000.0, None, 180, 5), 175,
        )

    def test_start_in_the_future_counts_as_no_time_used(self):
        self.assertEqual(
            ptl.publish_limit_minutes(1_000_000.0, 2_000_000.0, 180, 5),
            175,
        )

    def test_more_time_used_never_raises_the_limit(self):
        start = 1_000_000.0
        limits = [
            ptl.publish_limit_minutes(start + m * 60, start, 180, 5)
            for m in range(0, 200, 7)
        ]
        self.assertEqual(limits, sorted(limits, reverse=True))

    def test_normal_run_leaves_far_more_than_publish_needs(self):
        # A 103-minute run (2026-12-21 scheduled run) spends about 94
        # minutes before publish, which itself took under 9 minutes.
        start = 1_000_000.0
        limit = ptl.publish_limit_minutes(start + 94 * 60, start, 180, 5)
        self.assertEqual(limit, 81)
        self.assertGreater(limit, 9 * 5)


class ShouldSkipPublishTests(unittest.TestCase):
    """Publish is skipped when under a minute is left after the reserve."""

    def test_skip_boundary(self):
        start = 1_000_000.0
        cases = [(0, False), (100, False), (174, False), (175, True),
                 (179, True), (180, True), (500, True)]
        for used_min, expected in cases:
            with self.subTest(used_min=used_min):
                now = start + used_min * 60
                self.assertIs(
                    ptl.should_skip_publish(now, start, 180, 5), expected,
                )

    def test_partial_minute_rounds_against_publish(self):
        start = 1_000_000.0
        now = start + 174 * 60 + 1
        self.assertTrue(ptl.should_skip_publish(now, start, 180, 5))

    def test_unknown_start_never_skips(self):
        self.assertFalse(
            ptl.should_skip_publish(1_000_000.0, None, 180, 5),
        )
        self.assertFalse(
            ptl.should_skip_publish(1_000_000.0, 2_000_000.0, 180, 5),
        )

    def test_skip_exactly_when_the_floor_would_apply(self):
        start = 1_000_000.0
        for used_min in range(160, 190):
            with self.subTest(used_min=used_min):
                now = start + used_min * 60
                left = ptl.minutes_left_for_publish(now, start, 180, 5)
                self.assertIs(
                    ptl.should_skip_publish(now, start, 180, 5), left < 1,
                )
                self.assertEqual(
                    ptl.publish_limit_minutes(now, start, 180, 5),
                    max(left, 1),
                )


class MainTests(unittest.TestCase):
    """``main()`` prints ``minutes=<n>`` and never fails the run."""

    def _run(self, env: dict[str, str], now: float) -> tuple[int, str]:
        """Run ``main()``; return its exit code and its stdout."""
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ptl.time, "time", return_value=now), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(io.StringIO()):
            code = ptl.main()
        return code, stdout.getvalue()

    def test_writes_minutes_from_env(self):
        code, text = self._run(
            {
                "JOB_START_EPOCH": "1000000",
                "JOB_TIMEOUT_MINUTES": "180",
                "POST_PUBLISH_RESERVE_MINUTES": "5",
            },
            now=1_000_000 + 150 * 60,
        )
        self.assertEqual(code, 0)
        self.assertEqual(text, "minutes=25\nskip=false\n")

    def test_unusable_start_falls_back_to_no_time_used(self):
        for raw in ("", "abc", "-5", "0", "12.5"):
            with self.subTest(raw=raw):
                code, text = self._run(
                    {
                        "JOB_START_EPOCH": raw,
                        "JOB_TIMEOUT_MINUTES": "180",
                        "POST_PUBLISH_RESERVE_MINUTES": "5",
                    },
                    now=2_000_000.0,
                )
                self.assertEqual(code, 0)
                self.assertEqual(text, "minutes=175\nskip=false\n")

    def test_missing_env_uses_defaults(self):
        code, text = self._run({}, now=2_000_000.0)
        self.assertEqual(code, 0)
        self.assertEqual(
            text,
            "minutes=%d\nskip=false\n" % (
                ptl.DEFAULT_JOB_TIMEOUT_MINUTES
                - ptl.DEFAULT_POST_PUBLISH_RESERVE_MINUTES
            ),
        )

    def test_unusable_numbers_use_defaults(self):
        code, text = self._run(
            {
                "JOB_START_EPOCH": "1000000",
                "JOB_TIMEOUT_MINUTES": "soon",
                "POST_PUBLISH_RESERVE_MINUTES": "-1",
            },
            now=1_000_000 + 60 * 60,
        )
        self.assertEqual(code, 0)
        self.assertEqual(text, "minutes=115\nskip=false\n")

    def test_output_is_always_a_positive_integer(self):
        code, text = self._run(
            {
                "JOB_START_EPOCH": "1000000",
                "JOB_TIMEOUT_MINUTES": "180",
                "POST_PUBLISH_RESERVE_MINUTES": "5",
            },
            now=1_000_000 + 400 * 60,
        )
        self.assertEqual(code, 0)
        self.assertRegex(text, r"^minutes=[1-9][0-9]*\n")
        self.assertEqual(text, "minutes=1\nskip=true\n")

    def test_stdout_is_only_the_output_line(self):
        # stdout is appended to $GITHUB_OUTPUT by the workflow, so the
        # human-readable detail must go to stderr.
        stdout, stderr = io.StringIO(), io.StringIO()
        env = {"JOB_START_EPOCH": "1000000"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(
                    ptl.time, "time", return_value=1_000_000 + 600), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(ptl.main(), 0)
        self.assertEqual(stdout.getvalue(), "minutes=165\nskip=false\n")
        self.assertIn("Publish time limit: 165 min", stderr.getvalue())

    def test_script_never_opens_a_file(self):
        # The workflow redirects stdout; the script takes no path from
        # the environment.
        source = _SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("open(", source)
        self.assertNotIn('getenv("GITHUB_OUTPUT")', source)


class WorkflowWiringTests(unittest.TestCase):
    """The workflow lines the limit depends on stay in place."""

    @classmethod
    def setUpClass(cls):
        cls.text = _WORKFLOW.read_text(encoding="utf-8")

    def test_job_start_is_recorded_by_the_first_step(self):
        first = self.text.index("    steps:\n") + len("    steps:\n")
        self.assertTrue(
            self.text[first:].startswith("      - name: Record job start\n"),
            "Record job start must stay the first step of the job",
        )
        block = _step_block(self.text, "Record job start")
        self.assertIn("id: job_start", block)
        self.assertIn('echo "epoch=$(date +%s)" >> "$GITHUB_OUTPUT"', block)

    def test_limit_step_job_timeout_equals_the_job_timeout(self):
        job = re.search(r"^    timeout-minutes: (\d+)$", self.text, re.M)
        self.assertIsNotNone(job)
        block = _step_block(self.text, "Compute publish time limit")
        step = re.search(r"JOB_TIMEOUT_MINUTES: '(\d+)'", block)
        self.assertIsNotNone(step)
        self.assertEqual(
            step.group(1), job.group(1),
            "JOB_TIMEOUT_MINUTES in 'Compute publish time limit' must "
            "equal the job's timeout-minutes; change both together",
        )
        self.assertEqual(
            int(job.group(1)), ptl.DEFAULT_JOB_TIMEOUT_MINUTES,
        )

    def test_limit_step_cannot_fail_the_run(self):
        block = _step_block(self.text, "Compute publish time limit")
        self.assertIn("id: publish_limit", block)
        self.assertIn("continue-on-error: true", block)
        self.assertIn(
            "JOB_START_EPOCH: ${{ steps.job_start.outputs.epoch }}", block,
        )
        self.assertIn(
            'run: python scripts/publish_time_limit.py >> "$GITHUB_OUTPUT"',
            block,
        )
        self.assertRegex(block, r"POST_PUBLISH_RESERVE_MINUTES: '\d+'")

    def test_publish_step_uses_the_limit_and_stays_non_fatal(self):
        block = _step_block(self.text, "Publish artifacts to Supabase")
        self.assertIn("continue-on-error: true", block)
        self.assertIn(
            "if: always() && steps.exec.outputs.should_run == 'true'"
            " && steps.publish_limit.outputs.skip != 'true'",
            block,
        )
        self.assertIn(
            "timeout-minutes: ${{ fromJSON("
            "steps.publish_limit.outputs.minutes || '30') }}",
            block,
        )

    def test_step_order(self):
        order = [
            "      - name: Generate reports\n",
            "      - name: Compute publish time limit\n",
            "      - name: Publish artifacts to Supabase\n",
            "      - name: Note incomplete Supabase publish\n",
            "      - name: Organize artifacts by Work Request\n",
        ]
        positions = [self.text.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))

    def test_incomplete_publish_is_reported(self):
        block = _step_block(self.text, "Note incomplete Supabase publish")
        self.assertIn(
            "if: always() && (steps.publish_supabase.outcome == 'failure'"
            " || steps.publish_limit.outputs.skip == 'true')",
            block,
        )
        self.assertIn("::warning title=Supabase publish incomplete::", block)
        self.assertIn("$GITHUB_STEP_SUMMARY", block)


if __name__ == "__main__":
    unittest.main()
