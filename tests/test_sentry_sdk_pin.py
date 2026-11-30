"""Guard the sentry-sdk major-version ceiling in requirements.txt.

sentry-sdk 3.0 removed ``sentry_sdk.start_transaction`` and the
``ThreadingIntegration(propagate_hub=...)`` keyword. With an open
``>=2.54.0`` range, pip installed 3.x on the runner and every
production run died before discovery (2026-11-29). The pipeline is
written against the 2.x API, so the range must stay below 3 until a
deliberate, reviewed migration.
"""

from __future__ import annotations

import re
from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"


def _sentry_requirement() -> str:
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if re.match(r"^sentry[-_]sdk\b", line, flags=re.IGNORECASE):
            return line.replace(" ", "")
    raise AssertionError("sentry-sdk is missing from requirements.txt")


def test_sentry_sdk_is_capped_below_3() -> None:
    spec = _sentry_requirement()
    exact = re.search(r"==(\d+)\.", spec)
    capped = re.search(r"<3(\.0)*(,|$)", spec)
    assert capped or (exact and int(exact.group(1)) < 3), (
        f"{spec!r} lets sentry-sdk 3.x install; the pipeline uses the "
        "2.x API (start_transaction, propagate_hub)"
    )


def test_sentry_sdk_keeps_structured_log_floor() -> None:
    spec = _sentry_requirement()
    assert ">=2.54.0" in spec or "==2." in spec, spec


def test_installed_sentry_sdk_has_the_apis_the_pipeline_calls() -> None:
    import inspect

    import sentry_sdk
    from sentry_sdk.integrations.threading import ThreadingIntegration

    assert hasattr(sentry_sdk, "start_transaction")
    params = inspect.signature(ThreadingIntegration.__init__).parameters
    assert "propagate_hub" in params
