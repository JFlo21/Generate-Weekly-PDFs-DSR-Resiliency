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

import pytest

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"
_FLOOR = (2, 54)


def _sentry_requirement() -> str:
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if re.match(r"^sentry[-_]sdk\b", line, flags=re.IGNORECASE):
            return line.replace(" ", "")
    raise AssertionError("sentry-sdk is missing from requirements.txt")


def _version(text: str) -> tuple[int, ...]:
    parts = [int(part) for part in re.findall(r"\d+", text)]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _blocks_3x(spec: str) -> bool:
    """True when ``spec`` cannot resolve to sentry-sdk 3.x or later."""
    exact = re.search(r"==([\d.]+)", spec)
    if exact:
        return _version(exact.group(1)) < (3,)
    ceiling = re.search(r"<(=?)([\d.]+)", spec)
    if not ceiling:
        return False
    bound = _version(ceiling.group(2))
    return bound < (3,) if ceiling.group(1) else bound <= (3,)


def _meets_floor(spec: str) -> bool:
    """True when ``spec`` cannot resolve below 2.54.0."""
    exact = re.search(r"==([\d.]+)", spec)
    if exact:
        return _version(exact.group(1)) >= _FLOOR
    floor = re.search(r">=([\d.]+)", spec)
    return bool(floor) and _version(floor.group(1)) >= _FLOOR


def test_sentry_sdk_is_capped_below_3() -> None:
    spec = _sentry_requirement()
    assert _blocks_3x(spec), (
        f"{spec!r} lets sentry-sdk 3.x install; the pipeline uses the "
        "2.x API (start_transaction, propagate_hub)"
    )


def test_sentry_sdk_keeps_structured_log_floor() -> None:
    spec = _sentry_requirement()
    assert _meets_floor(spec), (
        f"{spec!r} allows sentry-sdk below 2.54.0, which has no "
        "sentry_sdk.logger for structured logs"
    )


@pytest.mark.parametrize(
    ("spec", "blocks_3x", "meets_floor"),
    [
        ("sentry-sdk>=2.54.0,<3", True, True),
        ("sentry-sdk>=2.54.0,<3.0.0", True, True),
        ("sentry-sdk==2.77.0", True, True),
        ("sentry-sdk>=2.54.0", False, True),
        ("sentry-sdk>=2.54.0,<4", False, True),
        ("sentry-sdk>=2.54.0,<=3.0.0", False, True),
        ("sentry-sdk==3.0.1", False, True),
        ("sentry-sdk==2.53.0", True, False),
        ("sentry-sdk>=2.0.0,<3", True, False),
        ("sentry-sdk<3", True, False),
    ],
)
def test_spec_guards(spec: str, blocks_3x: bool, meets_floor: bool) -> None:
    assert _blocks_3x(spec) is blocks_3x
    assert _meets_floor(spec) is meets_floor


def test_installed_sentry_sdk_has_the_apis_the_pipeline_calls() -> None:
    import inspect

    import sentry_sdk
    from sentry_sdk.integrations.threading import ThreadingIntegration

    assert hasattr(sentry_sdk, "start_transaction")
    params = inspect.signature(ThreadingIntegration.__init__).parameters
    assert "propagate_hub" in params
