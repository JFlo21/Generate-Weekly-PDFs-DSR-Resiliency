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
      built by ``build_smartsheet_client``, whose ``RateLimitAwareBackoff``
      waits about 60s (Smartsheet's documented advice for a 429), at most
      twice, inside the SDK for every call, wrapped or not. That covers
      every 429, including one whose body cannot be read. Retrying here as
      well would multiply the requests sent while the token is already over
      its limit.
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
      ``ApiError`` above (Sentry PYTHON-6X, PR #128). The status is read
      back from the logger's frame (``json_error_http_status``) and the
      error is handled as that status would be: a 2xx or transient 5xx gets
      the exponential backoff and any other status (e.g. a permanent 403)
      is re-raised at once. An error with no recoverable status keeps the
      exponential retry.
    - ``MalformedResponseError`` — a 2xx whose body is not JSON. The SDK
      RETURNS an ``OperationErrorResult`` for it instead of raising, even
      with ``errors_as_exceptions(True)``, so it would otherwise count as
      a success. ``raise_if_malformed`` converts it; the helper applies it
      to whatever ``func`` returns.
* Every backoff is jittered (up to ``_BACKOFF_JITTER_SECONDS``) so parallel
  workers that fail together do not all retry together.
* NEVER retry a non-transient error (e.g. a programming ``ValueError``): it is
  re-raised immediately so real bugs surface fast.
* No new attempt starts once the sleep so far, 429 waits inside the SDK
  included, would pass ``max_total_sleep``. The attempt already running can
  still wait out a 429 (up to about two minutes), so one call sleeps about
  ``max_total_sleep`` plus two minutes at worst. That keeps a single stuck
  call from consuming the session ``TIME_BUDGET_MINUTES`` — the failure
  mode behind the 2026-04-22 prefetch stall (see ``pipeline.config``).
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

import requests
import smartsheet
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
    "build_smartsheet_client",
    "json_error_http_status",
    "is_transient_network_error",
    "is_cell_limit_error",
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
# Seconds the current thread has spent waiting out 429s. The waits happen
# inside the SDK, where smartsheet_call_with_retry cannot see them.
_rate_limit_waits = threading.local()
# The SDK's own default window for its other retryable codes (4001/4002/4004).
_SDK_MAX_RETRY_SECONDS: int = 30


class MalformedResponseError(Exception):
    """Smartsheet answered with a success status but a non-JSON body.

    ``status_code`` is the HTTP status of that reply, or None if unknown.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# Typed exceptions that get an exponential backoff. Three groups (a
# ``json.JSONDecodeError`` has its own status-aware branch in the helper):
#   (1) Smartsheet API codes the SDK marks should_retry=True — it retries them
#       inside its own ~15s window; we add a bounded secondary backoff.
#   (2) The SDK's transport-layer wrappers. This is the load-bearing fix: real
#       connection/timeout drops reach app code as ``UnexpectedRequestError``
#       (the SDK's ``_request`` wraps ``requests.RequestException``), and an SSL
#       handshake failure as a bare ``HttpError``. Matching by TYPE catches the
#       failures that the old class-name list silently missed. ``HttpError``
#       also covers ``InternalServerError`` (HTTP 500, an ``HttpError`` subclass
#       whose own constructor is broken in SDK 3.9.0, so it is rarely raised).
#   (3) ``MalformedResponseError``: a 2xx the SDK could not parse and handed
#       back as a return value instead of raising.
_TRANSIENT_EXC: tuple[type[BaseException], ...] = (
    ss_exc.UnexpectedErrorShouldRetryError,  # API 4004
    ss_exc.ServerTimeoutExceededError,       # API 4002
    ss_exc.SystemMaintenanceError,           # API 4001
    ss_exc.UnexpectedRequestError,           # SDK wrapper: requests.RequestException
    ss_exc.HttpError,                        # SDK wrapper: SSLError; base of 500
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


def json_error_http_status(exc: BaseException) -> int | None:
    """Return the HTTP status of the reply whose body raised ``exc``.

    The pinned SDK's ``Smartsheet._log_request`` runs ``json.loads`` on a
    body labelled ``application/json`` before it reads the status, so the
    ``JSONDecodeError`` it raises says nothing about the status. The
    traceback still holds that frame, whose ``response`` local carries it.
    Only the integer status is read, never the body. Returns None when the
    error did not come from that SDK frame.
    """
    status: int | None = None
    tb = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if (
            frame.f_code.co_name == "_log_request"
            and frame.f_globals.get("__name__") == "smartsheet.smartsheet"
        ):
            code = getattr(frame.f_locals.get("response"), "status_code", None)
            if isinstance(code, int) and not isinstance(code, bool):
                status = code
        tb = tb.tb_next
    return status


def _jitter() -> float:
    """Return a random spread in ``[0, _BACKOFF_JITTER_SECONDS]``."""
    return random.uniform(0.0, _BACKOFF_JITTER_SECONDS)


def _rate_limit_seconds_waited() -> float:
    """Return how long this thread has waited out 429s so far."""
    return getattr(_rate_limit_waits, "seconds", 0.0)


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
            f"Smartsheet returned HTTP {status} with a non-JSON body",
            status if isinstance(status, int) else None,
        )
    return result


class RateLimitAwareBackoff(AbstractUserCalcBackoff):
    """SDK retry policy: one long wait per 429, SDK defaults otherwise.

    ``build_smartsheet_client`` passes it to the SDK as ``max_retry_time``. The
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
        _rate_limit_waits.seconds = _rate_limit_seconds_waited() + wait
        return wait


def _as_smartsheet_rate_limit(
    response: requests.Response, *_args: Any, **_kwargs: Any,
) -> None:
    """Session hook: give every 429 the body Smartsheet documents for it.

    The SDK recognises a rate limit by code 4003 in a JSON body. An HTML,
    empty or otherwise unreadable 429 would be raised at once, or as a
    ``json.JSONDecodeError``, without the wait.
    """
    if response.status_code != 429:
        return
    try:
        response.content  # read it, so the connection stays usable
    except requests.RequestException:
        pass  # a body cut off half-way is still a 429
    response._content = json.dumps({
        "errorCode": RATE_LIMIT_API_CODE, "message": "Rate limit exceeded.",
    }).encode()
    response._content_consumed = True
    response.headers["Content-Type"] = "application/json"


def build_smartsheet_client(
    token: str, backoff: RateLimitAwareBackoff | None = None,
) -> Any:
    """Return an SDK client that treats every HTTP 429 the same way.

    Each 429, whatever its body, waits about 60s, at most twice per request,
    and is then raised as ``RateLimitExceededError``. Errors are raised, not
    returned. Build every client that uses this module with this function.

    Args:
        token: Smartsheet API access token.
        backoff: Pass one to read its ``rate_limit_hits`` afterwards.
    """
    client = smartsheet.Smartsheet(
        token, max_retry_time=backoff or RateLimitAwareBackoff())
    client.errors_as_exceptions(True)
    session = client._session
    session.hooks = {
        "response": [session.hooks["response"], _as_smartsheet_rate_limit]}
    # The SDK's transport resends a 429 that has a Retry-After header once by
    # itself, unlogged and on top of the waits above. 413 and 503 keep that.
    transport_retry = session.get_adapter("https://").max_retries
    transport_retry.RETRY_AFTER_STATUS_CODES = frozenset({413, 503})
    return client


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
        max_total_sleep: Ceiling (seconds) on the sleep so far, this
            helper's backoffs and the SDK's 429 waits together. The next
            backoff that would breach it ends the loop. It does not cut
            short a 429 wait inside the attempt that is running.

    Returns:
        Whatever ``func`` returns on the first successful attempt.

    Raises:
        The last transient exception once ``max_attempts`` or
        ``max_total_sleep`` is exhausted, or any non-transient exception
        immediately (never retried). A ``RateLimitExceededError`` is raised
        immediately too: ``RateLimitAwareBackoff`` has already waited.
    """
    slept = 0.0
    waited_before = _rate_limit_seconds_waited()
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return raise_if_malformed(func(*args, **kwargs))
        except ss_exc.RateLimitExceededError:
            raise  # RateLimitAwareBackoff already waited inside the SDK.
        except json.JSONDecodeError as exc:
            # Greptile review (PR #128): the SDK raises this for ANY
            # status whose application/json body is empty or not JSON,
            # so handle it by status. A 429 never gets here: see
            # build_smartsheet_client.
            status = json_error_http_status(exc)
            if not (
                status is None
                or 200 <= status <= 299
                or status in _RETRYABLE_HTTP_STATUS
            ):
                raise  # Permanent status (e.g. 403): fail fast.
            last_exc = exc
            backoff = float(2 ** (attempt - 1)) + _jitter()
            kind = f"JSONDecodeError http={status}"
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
        total_sleep = slept + _rate_limit_seconds_waited() - waited_before
        if attempt >= max_attempts or total_sleep + backoff > max_total_sleep:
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
