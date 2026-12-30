"""pipeline.retry — centralized transient-failure retry for Smartsheet calls.

Phase 10: a single source of truth for the retry-with-backoff logic that was
previously duplicated three times inside ``pipeline.orchestrate.main`` (target
+ PPP attachment pre-fetch, and Excel upload) and entirely ABSENT on the hot
discovery / per-sheet fetch path (``pipeline.discovery`` /
``pipeline.fetch``) — the path that drops a whole source sheet (and its
billing rows) on the first transient blip.

Design contract
---------------
* Retry ONLY the transient failures the Smartsheet SDK does not itself drive
  to success:
    - generic ``ApiError`` with ``error.result.code == 4000`` ("An unexpected
      error has occurred. Please retry.") — matched by RESULT CODE via
      ``_RETRYABLE_API_CODES``, NOT by exception type: the SDK maps no
      ``should_retry`` typed exception to 4000, so it never retries it. This
      is the real gap-filler on the oversized-response discovery / per-sheet
      fetch path.
    - generic ``ApiError`` with ``error.result.code == 0`` and a transient
      HTTP status (500/502/503/504) — matched via ``_RETRYABLE_HTTP_STATUS``.
      The SDK cannot parse a 5xx response body into a meaningful result
      code, so it wraps it as a code-0 ``ApiError`` it never retries either.
      This gap dropped source sheet "Resiliency Promax Database Backup 59"
      with 0 rows on a transient 503 (GENERATE-WEEKLY-EXCEL-89). Permanent
      codes (1006 not-found, 1002 auth) and 4xx statuses still fail fast on
      attempt 1.
    - ``InternalServerError`` — a raw HTTP 500, retried transitively as an
      ``HttpError`` subclass via ``_TRANSIENT_EXC`` (it carries no
      ``should_retry`` flag). This is a DISTINCT failure from API code 4000;
      the two share no code path (and 500 is rare — the SDK 3.9.0
      ``InternalServerError`` constructor is broken, so a raw 500 usually
      surfaces as its ``HttpError`` base anyway).
    - ``ServerTimeoutExceededError`` / ``UnexpectedErrorShouldRetryError`` —
      the SDK retries these inside its own ~15s window; we add a bounded
      secondary backoff for the case where that window is exhausted.
    - ``RateLimitExceededError`` — NOT retried by this helper. The client is
      built with ``RateLimitAwareBackoff``, which waits about 60s inside the
      SDK (Smartsheet's documented advice for a 429) for every call, wrapped
      or not. Retrying here as well would multiply the requests sent while
      the token is already over its limit.
    - transport-layer drops: the SDK's ``_request`` WRAPS every
      ``requests.RequestException`` (connection reset / read timeout) as
      ``UnexpectedRequestError`` and a ``requests.SSLError`` as a bare
      ``HttpError`` — so we retry those TYPES. (Matching by class name alone
      misses them, since neither name contains a network tag; the name-based
      ``is_transient_network_error`` remains only as a fallback for a raw
      requests/urllib3/ssl error that escapes the SDK's wrapping.)
    - ``json.JSONDecodeError`` — the SDK's response logger calls
      ``json.loads`` on any body labelled ``application/json`` before it
      looks at the HTTP status, so a 503 with an empty or HTML body under
      that content type escapes as this raw error instead of the code-0
      ``ApiError`` above (Sentry PYTHON-6X, PR #128).
    - ``MalformedResponseError`` — a 2xx whose body is not JSON. The SDK
      RETURNS an ``OperationErrorResult`` for it instead of raising, even
      with ``errors_as_exceptions(True)``, so it would otherwise count as
      a success. ``raise_if_malformed`` converts it; the helper applies it
      to whatever ``func`` returns.
* Every backoff is jittered (up to ``_BACKOFF_JITTER_SECONDS``) so parallel
  workers that fail together do not all retry together.
* NEVER retry a non-transient error (e.g. a programming ``ValueError``): it is
  re-raised immediately so real bugs surface fast.
* Total sleep across all attempts is bounded by ``max_total_sleep`` so a
  single stuck call can never consume the attachment-prefetch sub-budget or
  the session ``TIME_BUDGET_MINUTES`` — the failure mode behind the
  2026-04-22 prefetch stall (see ``pipeline.config`` budget knobs).
* On exhaustion the last exception is re-raised. Callers decide the policy:
  the attachment paths degrade (``return (row_id, [])``); discovery escalates
  to a SANITIZED Sentry capture (frame locals stripped) so a dropped source
  sheet is loud — without exfiltrating sampled row PII.

This module imports only the stdlib and the ``smartsheet`` SDK — no
``pipeline`` siblings — so it is safe to import anywhere with zero risk of an
import cycle.
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from typing import Any, Callable

import smartsheet.exceptions as ss_exc
from smartsheet.smartsheet import (
    AbstractUserCalcBackoff,
    DefaultCalcBackoff,
    OperationErrorResult,
)

__all__ = [
    "smartsheet_call_with_retry",
    "raise_if_malformed",
    "MalformedResponseError",
    "RateLimitAwareBackoff",
    "is_transient_network_error",
    "is_cell_limit_error",
    "as_rate_limit_error",
    "get_sheet_paged",
    "CELL_LIMIT_API_CODE",
    "CELL_LIMIT",
]

# Smartsheet API code 5732: "You have reached the cell limit of 500,000
# cells for this sheet" (HTTP 400, shouldRetry false). A sheet whose
# rows x columns exceed the limit answers every UNPAGED ``get_sheet``
# with it -- row_numbers, column_ids and rows_modified_since included --
# but still answers PAGED reads (page_size + page) with the same rows.
# Verified read-only against the live over-limit source sheet on
# 2026-12-21 (5,909 rows x 85 columns); see the living ledger.
CELL_LIMIT_API_CODE: int = 5732
CELL_LIMIT: int = 500_000

# Rows per page for the over-limit fallback. Each page is one request,
# so an over-limit sheet costs ceil(rows / page size) requests instead
# of one. Kept well under the row counts that trigger error 4000.
_PAGED_READ_PAGE_SIZE: int = 2000

# Full re-reads allowed when the sheet changes between two pages.
_PAGED_READ_MAX_PASSES: int = 3

# get_sheet filters under which a page may hold fewer rows than the
# sheet does, so the row total cannot be checked against the pages.
_ROW_FILTER_KWARGS: frozenset[str] = frozenset(
    {"row_ids", "row_numbers", "rows_modified_since", "filter_id"}
)

# Width (seconds) of the random spread applied to every backoff.
_BACKOFF_JITTER_SECONDS: float = 1.0

# Smartsheet API code 4003 (HTTP 429). The limit is counted per minute, so
# Smartsheet advises sleeping 60s. The elapsed ceiling leaves room for two
# such waits per request; a third 429 is raised to the caller.
RATE_LIMIT_API_CODE: int = 4003
_RATE_LIMIT_WAIT_SECONDS: float = 60.0
_RATE_LIMIT_MAX_ELAPSED_SECONDS: float = 150.0
# The SDK's own default window for its other retryable codes (4001/4002/4004).
_SDK_MAX_RETRY_SECONDS: int = 30


class MalformedResponseError(Exception):
    """Smartsheet answered with a success status but a non-JSON body."""


# Typed exceptions that get an exponential backoff. Four groups:
#   (1) Smartsheet API codes the SDK marks should_retry=True — it retries them
#       inside its own ~15s window; we add a bounded secondary backoff.
#   (2) The SDK's transport-layer wrappers. This is the load-bearing fix: real
#       connection/timeout drops reach app code as ``UnexpectedRequestError``
#       (the SDK's ``_request`` wraps ``requests.RequestException``), and an SSL
#       handshake failure as a bare ``HttpError``. Matching by TYPE catches the
#       failures that the old class-name list silently missed. ``HttpError``
#       also covers ``InternalServerError`` (HTTP 500, an ``HttpError`` subclass
#       whose own constructor is broken in SDK 3.9.0, so it is rarely raised).
#   (3) ``JSONDecodeError``: a malformed body labelled application/json, raised
#       by the SDK's response logger before it checks the HTTP status.
#   (4) ``MalformedResponseError``: a 2xx the SDK could not parse and handed
#       back as a return value instead of raising.
_TRANSIENT_EXC: tuple[type[BaseException], ...] = (
    ss_exc.UnexpectedErrorShouldRetryError,  # API 4004
    ss_exc.ServerTimeoutExceededError,       # API 4002
    ss_exc.SystemMaintenanceError,           # API 4001
    ss_exc.UnexpectedRequestError,           # SDK wrapper: requests.RequestException
    ss_exc.HttpError,                        # SDK wrapper: SSLError; base of 500
    json.JSONDecodeError,                    # non-JSON body (e.g. a bare 503)
    MalformedResponseError,                  # 2xx with a non-JSON body
)

# Generic ``ApiError`` *result codes* that are transient but which the SDK
# does NOT map to a ``should_retry`` typed exception, so it never retries
# them. 4000 ("An unexpected error has occurred. Please retry.") is the
# oversized-/failed-response error that hammers the discovery + per-sheet
# fetch path for large sheets (see ``pipeline.discovery`` line ~416). Any
# OTHER code (1006 not-found, 1002 auth, …) is permanent and re-raised at
# once — retrying it would only burn the time budget.
_RETRYABLE_API_CODES: frozenset[int] = frozenset({4000})

# Transient HTTP 5xx statuses that the Smartsheet SDK cannot parse into a
# meaningful ``error.result.code`` — it surfaces them as a generic ApiError
# with code 0 and never retries them itself. This was the real billing-drop
# gap: a 503 on the discovery / per-sheet fetch path raised on attempt 1
# with zero backoff, dropping the whole source sheet's rows
# (GENERATE-WEEKLY-EXCEL-89). 500/502/504 are wrapped the same way.
_RETRYABLE_HTTP_STATUS: frozenset[int] = frozenset({500, 502, 503, 504})

# Fallback only: class-name substring match for a RAW requests/urllib3/ssl
# error that somehow escapes the SDK's wrapping (normally these arrive as the
# types in _TRANSIENT_EXC above). Defense in depth; mirrors the inline list
# the orchestrate retry blocks used pre-consolidation.
_TRANSIENT_NETWORK_TAGS: tuple[str, ...] = (
    "RemoteDisconnected",
    "ConnectionError",
    "ConnectionReset",
    "SSLError",
    "SSLEOFError",
    "Timeout",
)


def is_transient_network_error(exc: BaseException) -> bool:
    """Return True if ``exc`` looks like a transient network drop.

    Matched by class-name substring so the concrete requests/urllib3/ssl
    exception types do not all have to be imported here.
    """
    name = type(exc).__name__
    return any(tag in name for tag in _TRANSIENT_NETWORK_TAGS)


def _api_error_code(exc: BaseException) -> int | None:
    """Best-effort extraction of a Smartsheet ``ApiError`` result code.

    Returns the integer code (e.g. 4000) or None when the error carries no
    parseable ``error.result.code`` — in which case it is treated as
    non-retryable.
    """
    try:
        return exc.error.result.code  # type: ignore[attr-defined]
    except AttributeError:
        return None


def _http_status_code(exc: BaseException) -> int | None:
    """Best-effort extraction of a Smartsheet ``ApiError`` HTTP status code.

    The SDK's ``ErrorResult`` carries a ``status_code`` property alongside
    ``code`` — populated when the response was a raw HTTP error (e.g. 503)
    the SDK could not parse into a meaningful ``code``. Returns the integer
    status or None when absent, in which case it is treated as
    non-retryable.
    """
    try:
        return exc.error.result.status_code  # type: ignore[attr-defined]
    except AttributeError:
        return None


def _jitter() -> float:
    """Return a random spread in ``[0, _BACKOFF_JITTER_SECONDS]``."""
    return random.uniform(0.0, _BACKOFF_JITTER_SECONDS)


def raise_if_malformed(result: Any) -> Any:
    """Return ``result``, or raise if the SDK could not parse the response.

    Call this directly on an SDK result that a wrapped function consumes
    itself instead of returning (the upload worker), because the retry
    helper only sees the wrapped function's own return value. The message
    carries the HTTP status only: the body is untrusted and the Actions
    logs are public.
    """
    if isinstance(result, OperationErrorResult):
        status = getattr(result.resp, "status_code", None)
        raise MalformedResponseError(
            f"Smartsheet returned HTTP {status} with a non-JSON body"
        )
    return result


class RateLimitAwareBackoff(AbstractUserCalcBackoff):
    """SDK retry policy: one long wait per 429, SDK defaults otherwise.

    Pass an instance as ``smartsheet.Smartsheet(max_retry_time=...)``. The
    SDK calls ``calc_backoff`` for every retryable error, including the ones
    it later recovers from by itself, so this is also the only place that
    sees every 429: the SDK's own logger is silenced in the facade.
    Thread-safe, because the parallel workers share one client.
    """

    def __init__(self) -> None:
        self._default = DefaultCalcBackoff(_SDK_MAX_RETRY_SECONDS)
        self._lock = threading.Lock()
        self._rate_limit_hits = 0

    @property
    def rate_limit_hits(self) -> int:
        """Number of 429 replies seen by this client so far."""
        with self._lock:
            return self._rate_limit_hits

    def calc_backoff(
        self,
        previous_attempts: int,
        total_elapsed_time: float,
        error_result: Any,
    ) -> float:
        """Return the seconds to sleep, or a negative number to give up."""
        if getattr(error_result, "code", None) != RATE_LIMIT_API_CODE:
            return self._default.calc_backoff(
                previous_attempts, total_elapsed_time, error_result
            )
        with self._lock:
            self._rate_limit_hits += 1
        wait = _RATE_LIMIT_WAIT_SECONDS + _jitter()
        if total_elapsed_time + wait > _RATE_LIMIT_MAX_ELAPSED_SECONDS:
            logging.warning(
                "🚦 Smartsheet rate limit (429): still limited after %.0fs, "
                "giving up on this request",
                total_elapsed_time,
            )
            return -1
        logging.warning(
            "🚦 Smartsheet rate limit (429): waiting %.0fs before retrying",
            wait,
        )
        return wait


def smartsheet_call_with_retry(
    func: Callable[..., Any],
    *args: Any,
    label: str = "Smartsheet call",
    max_attempts: int = 4,
    max_total_sleep: float = 90.0,
    **kwargs: Any,
) -> Any:
    """Call ``func(*args, **kwargs)``, retrying transient Smartsheet failures.

    Args:
        func: The Smartsheet SDK method (or any callable) to invoke.
        *args / **kwargs: Forwarded to ``func`` unchanged.
        label: Human-readable tag for the retry log lines.
        max_attempts: Total attempts (initial call + retries).
        max_total_sleep: Hard ceiling (seconds) on cumulative backoff across
            all retries. The next backoff that would breach it ends the loop.

    Returns:
        Whatever ``func`` returns on the first successful attempt.

    Raises:
        The last transient exception once ``max_attempts`` or
        ``max_total_sleep`` is exhausted, or any non-transient exception
        immediately (never retried). A ``RateLimitExceededError`` is raised
        immediately too: ``RateLimitAwareBackoff`` has already waited.
    """
    slept = 0.0
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return raise_if_malformed(func(*args, **kwargs))
        except ss_exc.RateLimitExceededError:
            raise  # RateLimitAwareBackoff already waited inside the SDK.
        except _TRANSIENT_EXC as exc:
            last_exc = exc
            backoff = float(2 ** (attempt - 1)) + _jitter()  # 1-2, 2-3, 4-5
            kind = type(exc).__name__
        except ss_exc.ApiError as exc:
            # Generic API error: retry the transient codes (4000) OR a
            # transient HTTP 5xx the SDK wrapped as a code-0 ApiError
            # (GENERATE-WEEKLY-EXCEL-89); any other code/status combo is
            # permanent and must surface immediately.
            code = _api_error_code(exc)
            status = _http_status_code(exc)
            if (
                code not in _RETRYABLE_API_CODES
                and status not in _RETRYABLE_HTTP_STATUS
            ):
                raise
            last_exc = exc
            backoff = float(2 ** (attempt - 1)) + _jitter()
            kind = f"ApiError code={code} http={status}"
        except Exception as exc:  # noqa: BLE001 — narrowed by the guard below.
            if not is_transient_network_error(exc):
                raise  # Non-transient (e.g. a real bug) — surface immediately.
            last_exc = exc
            backoff = float(2 ** (attempt - 1)) + _jitter()
            kind = type(exc).__name__

        # We only reach here via one of the except branches above, each of
        # which sets last_exc/backoff/kind. The assert narrows last_exc from
        # Optional for mypy and documents that invariant.
        assert last_exc is not None
        # A transient failure was caught. Stop if out of attempts or budget.
        if attempt >= max_attempts or slept + backoff > max_total_sleep:
            logging.warning(
                "⚠️ %s: giving up after %d attempt(s) (%s)",
                label,
                attempt,
                kind,
            )
            raise last_exc
        logging.warning(
            "⚠️ %s: %s on attempt %d/%d — retrying in %.1fs",
            label,
            kind,
            attempt,
            max_attempts,
            backoff,
        )
        time.sleep(backoff)
        slept += backoff

    # Unreachable: the loop always returns a value or raises above. The
    # explicit narrowing keeps mypy happy (a ternary in the raise does not
    # narrow ``last_exc`` away from ``None``).
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{label}: retry loop exited without returning")


def is_cell_limit_error(exc: BaseException) -> bool:
    """Return True for Smartsheet's over-the-cell-limit error (5732)."""
    return (
        isinstance(exc, ss_exc.ApiError)
        and _api_error_code(exc) == CELL_LIMIT_API_CODE
    )


def as_rate_limit_error(
    exc: BaseException,
) -> ss_exc.RateLimitExceededError | None:
    """Return ``exc`` as a ``RateLimitExceededError`` if it is a 429.

    The SDK names the error from the JSON body's 4003 code. A 429 without
    that code (an HTML page from a gateway, for example) arrives as a plain
    ``ApiError`` that was never waited out, so check the HTTP status too.
    """
    if isinstance(exc, ss_exc.RateLimitExceededError):
        return exc
    if isinstance(exc, ss_exc.ApiError) and _http_status_code(exc) == 429:
        return ss_exc.RateLimitExceededError(exc.error, exc.message)
    return None


def get_sheet_paged(
    client: Any,
    sheet_id: int,
    *,
    label: str = "Smartsheet paged read",
    page_size: int = _PAGED_READ_PAGE_SIZE,
    **kwargs: Any,
) -> Any:
    """Read one sheet page by page and return it as a single ``Sheet``.

    Fallback for a sheet over the cell limit (see
    ``CELL_LIMIT_API_CODE``): call it only after the normal unpaged
    read raised an error for which ``is_cell_limit_error`` is true.

    Smartsheet pages by row POSITION and applies row filters inside
    each page, so a filtered page can be empty while a later one is
    not. Every page up to ``total_row_count`` is therefore read; a
    short or empty page never ends the loop.

    Fail-closed: page 1 must report ``total_row_count`` (unless the
    call is an ``if_version_after`` probe, whose unchanged answer is
    abbreviated and returned as-is) and a sheet ``version``, all pages
    must report that same ``version`` and, for an unfiltered read, add
    up to ``total_row_count``. A mismatch means the sheet changed between
    pages (rows may be repeated or skipped) or the page count is
    unknown, so the whole read restarts, up to
    ``_PAGED_READ_MAX_PASSES`` times, and then raises ``RuntimeError``
    instead of returning a row set that may be incomplete.

    Each page is its own ``smartsheet_call_with_retry`` call with its
    own ``max_total_sleep``, so a page is as resilient as an unpaged
    read. The worst-case backoff of one paged read is therefore
    pages x passes x ``max_total_sleep``, not a single budget.

    Args:
        client: Smartsheet SDK client.
        sheet_id: Sheet to read.
        label: Tag for retry and warning log lines.
        page_size: Rows per page.
        **kwargs: Forwarded to ``client.Sheets.get_sheet`` unchanged
            (``column_ids``, ``row_numbers``, ...).

    Returns:
        The first page's ``Sheet`` with the rows of every page, in
        sheet order.

    Raises:
        RuntimeError: The pages stayed inconsistent on every pass.
        Exception: Whatever ``smartsheet_call_with_retry`` raises.
    """
    filtered = any(
        kwargs.get(name) is not None for name in _ROW_FILTER_KWARGS
    )
    reason = "not attempted"
    for attempt in range(1, _PAGED_READ_MAX_PASSES + 1):
        first = smartsheet_call_with_retry(
            client.Sheets.get_sheet,
            sheet_id,
            page_size=page_size,
            page=1,
            label=f"{label} (page 1)",
            **kwargs,
        )
        total = getattr(first, "total_row_count", None)
        if not isinstance(total, int) or isinstance(total, bool):
            if kwargs.get("if_version_after") is not None:
                # Abbreviated response to an unchanged
                # if_version_after probe: nothing to page through.
                return first
            # Copilot review (PR #463): without that probe a missing
            # row total cannot say how many pages exist, so page 1
            # is never returned as the whole sheet.
            reason = "response carried no total row count"
            logging.warning(
                "⚠️ %s: paged read inconsistent on pass %d/%d (%s)",
                label,
                attempt,
                _PAGED_READ_MAX_PASSES,
                reason,
            )
            continue
        version = getattr(first, "version", None)
        if version is None:
            # Copilot review (PR #463): two missing versions compare
            # equal, so the pages could never show that the sheet
            # changed between them.
            reason = "response carried no sheet version"
            logging.warning(
                "⚠️ %s: paged read inconsistent on pass %d/%d (%s)",
                label,
                attempt,
                _PAGED_READ_MAX_PASSES,
                reason,
            )
            continue
        if getattr(first, "rows", None) is None:
            first.rows = []
        rows = first.rows  # the SDK's own row list; later pages append
        page_count = max(1, -(-total // page_size))
        consistent = True
        for page in range(2, page_count + 1):
            nxt = smartsheet_call_with_retry(
                client.Sheets.get_sheet,
                sheet_id,
                page_size=page_size,
                page=page,
                label=f"{label} (page {page}/{page_count})",
                **kwargs,
            )
            if getattr(nxt, "version", None) != version:
                consistent = False
                reason = "sheet version changed between pages"
                break
            rows.extend(getattr(nxt, "rows", None) or [])
        if consistent and not filtered and len(rows) != total:
            consistent = False
            reason = f"pages held {len(rows)} rows, sheet reports {total}"
        if consistent:
            return first
        logging.warning(
            "⚠️ %s: paged read inconsistent on pass %d/%d (%s)",
            label,
            attempt,
            _PAGED_READ_MAX_PASSES,
            reason,
        )
    raise RuntimeError(
        f"{label}: paged read of sheet {sheet_id} stayed inconsistent "
        f"after {_PAGED_READ_MAX_PASSES} passes ({reason})"
    )
