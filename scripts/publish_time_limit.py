"""Compute the time limit for the "Publish artifacts to Supabase" step.

The weekly workflow's job has a hard ``timeout-minutes`` ceiling. The
publish step runs after the Python pipeline has exited (Smartsheet
uploads done, change-detection hashes saved) and takes about 0.44 s
per generated workbook, so on a very large run it could run into that
ceiling and get the whole job killed, skipping the later steps.

This script turns the time the job has left into a step-level
``timeout-minutes`` value: job limit, minus minutes already used, minus
a reserve for the steps that follow the publish step. When less than
one minute is left after the reserve, publishing is skipped instead, so
the later steps keep their time. It prints two lines on stdout,
``minutes=<n>`` and ``skip=true|false``; the workflow appends them to
``$GITHUB_OUTPUT``. The human-readable detail goes to stderr so it shows
in the step log without reaching the output file.

It never fails the run: unusable input falls back to "no time used"
(the limit then equals the job limit minus the reserve, which is the
behaviour before this step existed), and the result is always a
positive integer because GitHub rejects anything else.

Usage (GitHub Actions step)::

    python scripts/publish_time_limit.py >> "$GITHUB_OUTPUT"

Environment variables consumed:
    JOB_START_EPOCH               -- epoch seconds recorded by the job's
                                     first step
    JOB_TIMEOUT_MINUTES           -- the job's ``timeout-minutes``
    POST_PUBLISH_RESERVE_MINUTES  -- minutes kept for the later steps
"""

from __future__ import annotations

import math
import os
import sys
import time

DEFAULT_JOB_TIMEOUT_MINUTES = 180
DEFAULT_POST_PUBLISH_RESERVE_MINUTES = 5
MIN_LIMIT_MINUTES = 1


def _to_int(raw: str | None, default: int) -> int:
    """Return *raw* as a non-negative int, or *default* if unusable."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def elapsed_minutes(
    now_epoch: float, job_start_epoch: float | None,
) -> int | None:
    """Minutes since *job_start_epoch*, rounded up; ``None`` if unknown.

    A missing start, or one later than *now_epoch*, is unknown.
    """
    if job_start_epoch is None or job_start_epoch > now_epoch:
        return None
    return math.ceil((now_epoch - job_start_epoch) / 60)


def minutes_left_for_publish(
    now_epoch: float,
    job_start_epoch: float | None,
    job_timeout_minutes: int,
    reserve_minutes: int,
) -> int:
    """Whole minutes publish may use; zero or negative means none.

    ``job_timeout_minutes`` minus the minutes elapsed since
    *job_start_epoch* (rounded up) minus *reserve_minutes*. An unknown
    elapsed time counts as no time elapsed.
    """
    elapsed = elapsed_minutes(now_epoch, job_start_epoch) or 0
    return job_timeout_minutes - elapsed - reserve_minutes


def publish_limit_minutes(
    now_epoch: float,
    job_start_epoch: float | None,
    job_timeout_minutes: int,
    reserve_minutes: int,
) -> int:
    """Return the publish step's ``timeout-minutes`` (always >= 1).

    GitHub only accepts a positive integer, so the value is floored at
    one even when ``should_skip_publish`` says not to run the step.
    """
    left = minutes_left_for_publish(
        now_epoch, job_start_epoch, job_timeout_minutes, reserve_minutes,
    )
    return max(left, MIN_LIMIT_MINUTES)


def should_skip_publish(
    now_epoch: float,
    job_start_epoch: float | None,
    job_timeout_minutes: int,
    reserve_minutes: int,
) -> bool:
    """True when less than one minute is left after the reserve.

    Running publish then would eat the time kept for the later steps,
    or reach the job limit itself.
    """
    left = minutes_left_for_publish(
        now_epoch, job_start_epoch, job_timeout_minutes, reserve_minutes,
    )
    return left < MIN_LIMIT_MINUTES


def main() -> int:
    """Print the two output lines on stdout, the detail on stderr."""
    now = time.time()
    start_int = _to_int(os.getenv("JOB_START_EPOCH"), 0)
    start: float | None = float(start_int) if start_int > 0 else None
    job_timeout = _to_int(
        os.getenv("JOB_TIMEOUT_MINUTES"), DEFAULT_JOB_TIMEOUT_MINUTES,
    )
    reserve = _to_int(
        os.getenv("POST_PUBLISH_RESERVE_MINUTES"),
        DEFAULT_POST_PUBLISH_RESERVE_MINUTES,
    )
    limit = publish_limit_minutes(now, start, job_timeout, reserve)
    skip = should_skip_publish(now, start, job_timeout, reserve)

    elapsed = elapsed_minutes(now, start)
    used = "unknown" if elapsed is None else str(elapsed)
    print(
        f"Publish time limit: {limit} min "
        f"(job limit {job_timeout} min, {used} min used, "
        f"{reserve} min kept for later steps)"
        + (" -- no time left, publish will be skipped" if skip else ""),
        file=sys.stderr,
    )
    print(f"minutes={limit}")
    print(f"skip={'true' if skip else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
