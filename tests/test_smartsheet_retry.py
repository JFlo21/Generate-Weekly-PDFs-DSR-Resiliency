"""Unit tests for ``pipeline.retry.smartsheet_call_with_retry``.

The helper centralizes the transient-failure retry logic that was previously
duplicated three times inside ``pipeline.orchestrate.main`` and entirely
ABSENT on the hot discovery / per-sheet fetch path (``pipeline.fetch`` /
``pipeline.discovery``). It retries ONLY the transient failures the
Smartsheet SDK does not itself drive to success:

  * generic ``ApiError`` with ``error.result.code == 4000`` ("unexpected
    error, please retry" — the oversized-response failure that hammers the
    discovery / per-sheet fetch path; the SDK does NOT auto-retry it)
  * the typed ``should_retry`` exceptions (ServerTimeout 4002, Maintenance
    4001, UnexpectedShouldRetry 4004) for the case where the SDK's own retry
    window is exhausted
  * ``RateLimitExceededError`` 4003 is waited out by ``RateLimitAwareBackoff``
    inside the SDK (about 60s), and not retried again by the helper
  * network drops detected by class name (RemoteDisconnected, Timeout, …)
  * ``json.JSONDecodeError`` — a 5xx labelled application/json whose body is
    not JSON, which escapes the SDK's response logger (PR #128)
  * ``MalformedResponseError`` — a 2xx whose body is not JSON, which the SDK
    returns as an ``OperationErrorResult`` instead of raising (PR #128)

A non-transient error (a programming ``ValueError``, or an ``ApiError`` with a
PERMANENT code like 1006 not-found) is re-raised IMMEDIATELY — never retried.

Total sleep across all attempts is bounded by ``max_total_sleep`` so a single
call can never consume the attachment-prefetch / TIME_BUDGET window (the
2026-04-22 prefetch-stall incident). On exhaustion the last exception is
re-raised — callers decide whether to degrade (return ``[]``) or fail loud
(Sentry + raise).
"""
from __future__ import annotations

import io
import json
import sys
import traceback
from pathlib import Path
from unittest import mock

import pytest
import requests
import smartsheet
import smartsheet.exceptions as ss_exc
from urllib3.response import HTTPResponse

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline.retry import (  # noqa: E402
    MalformedResponseError,
    RateLimitAwareBackoff,
    build_smartsheet_client,
    smartsheet_call_with_retry,
)
from pipeline.upload import (  # noqa: E402
    create_target_sheet_map_with_quarantine,
)


def _api_error(code: int, message: str = "api error") -> ss_exc.ApiError:
    """Build a generic Smartsheet ``ApiError`` whose result code is ``code``.

    Mirrors the real SDK shape ``exc.error.result.code`` that the helper
    inspects to decide whether the code is transient (4000) or permanent.
    """
    err = mock.Mock()
    err.result.code = code
    return ss_exc.ApiError(err, message)


def _api_error_with_status(
    code: int, status_code: int, message: str = "api error"
) -> ss_exc.ApiError:
    """Build a generic ``ApiError`` with BOTH ``result.code`` and
    ``result.status_code`` set explicitly.

    Mirrors the real SDK shape for an HTTP 5xx it cannot parse into a
    meaningful result code: ``error.result.code == 0`` and
    ``error.result.status_code`` carrying the real HTTP status (e.g. 503).
    ``status_code`` is set explicitly to an int rather than relying on the
    auto-Mock attribute (which would compare unequal to any real int).
    """
    err = mock.Mock()
    err.result.code = code
    err.result.status_code = status_code
    return ss_exc.ApiError(err, message)


def _rate_limit_error() -> ss_exc.RateLimitExceededError:
    # RateLimitExceededError(error, message) — should_retry=True in the SDK.
    return ss_exc.RateLimitExceededError(None, "rate limit exceeded")


def _server_timeout_error() -> ss_exc.ServerTimeoutExceededError:
    return ss_exc.ServerTimeoutExceededError(None, "server timeout")


def _unexpected_request_error() -> ss_exc.UnexpectedRequestError:
    # The SDK's _request wraps every requests.RequestException (connection
    # reset / read timeout / chunked-encoding) as this type — NOT the raw
    # requests exception. This is what actually reaches app code on a drop.
    return ss_exc.UnexpectedRequestError(None, None)


def _http_error_ssl() -> ss_exc.HttpError:
    # The SDK's _request wraps requests.exceptions.SSLError as a bare HttpError.
    return ss_exc.HttpError(500, "SSL handshake failed")


class _NamedTransient(Exception):
    """Stand-in for a requests network drop matched by class name."""


_NamedTransient.__name__ = "ConnectionResetError"


def test_returns_value_immediately_on_success():
    func = mock.Mock(return_value="ok")
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, 1, 2, key="v")
    assert result == "ok"
    func.assert_called_once_with(1, 2, key="v")
    slept.assert_not_called()


def test_retries_api_error_4000_then_succeeds():
    func = mock.Mock(side_effect=[_api_error(4000), _api_error(4000), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 3
    assert slept.call_count == 2  # two failures → two backoffs


def test_retries_typed_server_timeout_then_succeeds():
    func = mock.Mock(side_effect=[_server_timeout_error(), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_raises_after_exhausting_attempts_on_4000():
    func = mock.Mock(side_effect=_api_error(4000))
    with mock.patch("pipeline.retry.time.sleep"):
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(func, max_attempts=4)
    assert func.call_count == 4  # all attempts used


# --- GENERATE-WEEKLY-EXCEL-89: HTTP 5xx wrapped as a generic code-0 ApiError ---
# The SDK cannot parse a 5xx body into a meaningful result code, so it wraps
# it as ApiError with result.code == 0 and result.status_code == 5xx. Prior
# to the fix these dropped a whole source sheet on attempt 1 with zero
# backoff (the "Resiliency Promax Database Backup 59" 0-row billing gap).


def test_retries_api_error_status_503_then_succeeds():
    func = mock.Mock(side_effect=[_api_error_with_status(0, 503), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    assert slept.call_count == 1


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_retries_api_error_5xx_status_then_succeeds(status_code):
    func = mock.Mock(side_effect=[_api_error_with_status(0, status_code), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_permanent_code_and_4xx_status_raises_immediately():
    # Fail-fast preserved: a permanent code (1006 not-found) with a 4xx
    # status must still raise on attempt 1 with no backoff.
    func = mock.Mock(side_effect=_api_error_with_status(1006, 404, "not found"))
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(func, max_attempts=4)
    func.assert_called_once()
    slept.assert_not_called()


def test_raises_after_exhausting_attempts_on_status_503():
    func = mock.Mock(side_effect=_api_error_with_status(0, 503))
    with mock.patch("pipeline.retry.time.sleep"):
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(func, max_attempts=4)
    assert func.call_count == 4  # all attempts used


def test_rate_limit_is_not_retried_again_by_the_helper():
    # RateLimitAwareBackoff already waited inside the SDK; retrying here too
    # would multiply the requests sent while over the limit.
    func = mock.Mock(side_effect=_rate_limit_error())
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ss_exc.RateLimitExceededError):
            smartsheet_call_with_retry(func, max_attempts=4)
    func.assert_called_once()
    slept.assert_not_called()


@pytest.mark.parametrize("make_exc", [
    lambda: _api_error(4000),
    lambda: _server_timeout_error(),
    lambda: json.JSONDecodeError("Expecting value", "", 0),
    lambda: _NamedTransient(),
])
def test_transient_backoff_is_exponential_plus_jitter(make_exc):
    exc = make_exc()
    func = mock.Mock(side_effect=exc)
    with mock.patch("pipeline.retry.time.sleep") as slept, \
            mock.patch("pipeline.retry.random.uniform",
                       side_effect=[0.25, 0.5, 0.75, 0.0]) as uniform:
        with pytest.raises(type(exc)):
            smartsheet_call_with_retry(func, max_attempts=4)
    assert [c.args[0] for c in slept.call_args_list] == [1.25, 2.5, 4.75]
    uniform.assert_called_with(0.0, 1.0)


def test_retries_json_decode_error_then_succeeds():
    func = mock.Mock(
        side_effect=[json.JSONDecodeError("Expecting value", "", 0), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_exhausted_json_decode_error_keeps_original_traceback():
    sentinel = json.JSONDecodeError("Expecting value", "", 0)
    calls = []

    def failing_sdk_call():
        calls.append(1)
        raise sentinel

    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(json.JSONDecodeError) as excinfo:
            smartsheet_call_with_retry(failing_sdk_call, max_attempts=3)
    assert excinfo.value is sentinel
    assert len(calls) == 3
    assert slept.call_count == 2  # no sleep after the final attempt
    # Sentry must still see the frame that failed, not only the re-raise.
    frames = traceback.extract_tb(excinfo.value.__traceback__)
    assert frames[-1].name == "failing_sdk_call"


@pytest.mark.parametrize("body", [b"", b"<html>unavailable</html>"])
def test_real_sdk_503_with_malformed_json_body_is_retried(body):
    # Runs the pinned SDK with only its HTTP session stubbed, so an SDK
    # upgrade that changes what a malformed 503 raises is caught here.
    client = smartsheet.Smartsheet("fake-token")
    client.errors_as_exceptions(True)
    sheet = {"id": 1, "name": "s", "version": 3, "columns": [], "rows": []}
    replies = [(503, body), (200, json.dumps(sheet).encode())]
    requested = []

    def send(request, **_kwargs):
        status, content = replies[len(requested)]
        requested.append(request.url)
        response = requests.Response()
        response.status_code = status
        response._content = content
        response.headers["Content-Type"] = "application/json"
        response.request = request
        return response

    with mock.patch.object(client._session, "send", side_effect=send), \
            mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(
            client.Sheets.get_sheet, 1, column_ids="11,22")
    assert result.version == 3
    assert len(requested) == 2
    slept.assert_called_once()


class _FakeTransport(requests.adapters.HTTPAdapter):
    """Answers with ``replies``, a list of ``(status, content_type, body)``;
    the last one repeats."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies
        self.requested = []
        self.bodies = []

    def send(self, request, **_kwargs):
        status, content_type, content = self.replies[
            min(len(self.requested), len(self.replies) - 1)]
        self.requested.append(request.url)
        body = request.body
        self.bodies.append(body.read() if hasattr(body, "read") else body)
        return self.build_response(request, HTTPResponse(
            body=io.BytesIO(content), status=status, preload_content=False,
            headers={"Content-Type": content_type}))


def _client_with_replies(replies, backoff=None):
    """The pipeline's own client; only its network transport is replaced."""
    client = build_smartsheet_client("fake-token", backoff)
    transport = _FakeTransport(replies)
    client._session.mount("https://", transport)
    return client, transport.requested


_HTML_200 = (200, "text/html", b"<html>secret-body</html>")


def _target_sheet_reply():
    sheet = {
        "id": 1, "name": "target", "version": 3,
        "columns": [{"id": 11, "title": "Work Request #",
                     "type": "TEXT_NUMBER"}],
        "rows": [{"id": 101, "cells": [
            {"columnId": 11, "value": "90101", "displayValue": "90101"}]}],
    }
    return (200, "application/json", json.dumps(sheet).encode())


def test_real_sdk_200_with_non_json_body_is_retried():
    client, requested = _client_with_replies(
        [_HTML_200, _target_sheet_reply()])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
    assert result.version == 3
    assert len(requested) == 2
    slept.assert_called_once()


def test_exhausted_non_json_200_raises_without_leaking_the_body():
    client, requested = _client_with_replies([_HTML_200])
    with mock.patch("pipeline.retry.time.sleep"):
        with pytest.raises(MalformedResponseError) as excinfo:
            smartsheet_call_with_retry(
                client.Sheets.get_sheet, 1, max_attempts=3)
    assert len(requested) == 3
    assert "200" in str(excinfo.value)
    assert "secret-body" not in str(excinfo.value)


@pytest.mark.parametrize("bad_reply", [
    _HTML_200,
    (503, "application/json", b""),
    (503, "text/html", b"<html>unavailable</html>"),
])
def test_target_sheet_map_survives_one_failed_read(bad_reply):
    client, requested = _client_with_replies(
        [bad_reply, _target_sheet_reply()])
    with mock.patch("pipeline.retry.time.sleep"):
        target_map, sheet, _ = create_target_sheet_map_with_quarantine(
            client, 1)
    assert list(target_map) == ["90101"]
    assert sheet.version == 3
    assert len(requested) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_real_sdk_malformed_permanent_4xx_is_not_retried(status):
    client, requested = _client_with_replies(
        [(status, "application/json", b"<html>denied</html>")])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(json.JSONDecodeError):
            smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
    assert len(requested) == 1
    slept.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_real_sdk_html_permanent_4xx_is_not_retried(status):
    # Graphify review (PR #128): only a 2xx with a non-JSON body comes
    # back as an OperationErrorResult; the SDK raises for these.
    client, requested = _client_with_replies(
        [(status, "text/html", b"<html>denied</html>")])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
    assert len(requested) == 1
    slept.assert_not_called()


def test_real_sdk_200_labelled_json_with_bad_body_is_retried():
    client, requested = _client_with_replies(
        [(200, "application/json", b"<html></html>"), _target_sheet_reply()])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
    assert result.version == 3
    assert len(requested) == 2
    slept.assert_called_once()


def test_json_error_status_is_none_outside_the_sdk_logger():
    from pipeline.retry import json_error_http_status

    try:
        json.loads("")
    except json.JSONDecodeError as exc:
        assert json_error_http_status(exc) is None


def test_target_sheet_map_persistent_failure_does_not_stop_the_run():
    client, requested = _client_with_replies(
        [(503, "text/html", b"<html>unavailable</html>")])
    with mock.patch("pipeline.retry.time.sleep"):
        result = create_target_sheet_map_with_quarantine(client, 1)
    assert result == ({}, None, frozenset())
    assert len(requested) == 4


class _FakeClock:
    """Stands in for the SDK's ``time`` module: sleeping moves the clock."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _error_reply(status, code):
    body = json.dumps({"errorCode": code, "message": "nope"}).encode()
    return (status, "application/json", body)


# Every form a 429 can take. The pinned SDK waits only for the first one by
# itself, raises the next two at once and cannot parse the last two.
_ALL_429S = pytest.mark.parametrize("limited", [
    _error_reply(429, 4003),
    (429, "text/html", b"<html>Too Many Requests</html>"),
    (429, "application/json", b'{"message": "Too Many Requests"}'),
    (429, "application/json", b""),
    (429, "application/json;charset=UTF-8", b"<html>secret-body</html>"),
], ids=["4003", "html", "no-code", "empty", "html-labelled-json"])


@_ALL_429S
@pytest.mark.parametrize("wrapped", [True, False])
def test_every_429_waits_a_minute_once_then_succeeds(limited, wrapped):
    backoff = RateLimitAwareBackoff()
    client, requested = _client_with_replies(
        [limited, _target_sheet_reply()], backoff)
    clock = _FakeClock()
    with mock.patch("smartsheet.smartsheet.time", clock):
        result = (
            smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
            if wrapped else client.Sheets.get_sheet(1))
    assert result.version == 3
    assert len(requested) == 2
    assert len(clock.sleeps) == 1
    assert 60.0 <= clock.sleeps[0] <= 61.0
    assert backoff.rate_limit_hits == 1


@_ALL_429S
@pytest.mark.parametrize("wrapped", [True, False])
def test_every_persistent_429_stops_after_two_waits(limited, wrapped):
    backoff = RateLimitAwareBackoff()
    client, requested = _client_with_replies([limited], backoff)
    clock = _FakeClock()
    with mock.patch("smartsheet.smartsheet.time", clock), \
            mock.patch("pipeline.retry.time.sleep") as helper_slept:
        with pytest.raises(ss_exc.RateLimitExceededError) as excinfo:
            if wrapped:
                smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
            else:
                client.Sheets.get_sheet(1)
    assert len(requested) == 3
    assert len(clock.sleeps) == 2
    helper_slept.assert_not_called()
    assert backoff.rate_limit_hits == 3
    assert "secret-body" not in str(excinfo.value)


@pytest.mark.parametrize("length", ["4", "400"])
def test_the_body_of_a_429_is_read_before_it_is_replaced(length):
    # Closing the connection with the body unread can end the process: the
    # facade restores the default SIGPIPE action. "400" is a body cut short.
    from pipeline.retry import _as_smartsheet_rate_limit

    raw = HTTPResponse(
        body=io.BytesIO(b"busy"), status=429, preload_content=False,
        headers={"Content-Type": "text/html", "Content-Length": length},
        enforce_content_length=True)
    response = requests.adapters.HTTPAdapter().build_response(
        requests.Request("GET", "https://example.test/").prepare(), raw)
    _as_smartsheet_rate_limit(response)
    assert raw.tell() == 4
    assert response.json()["errorCode"] == 4003


def test_retry_after_does_not_add_a_hidden_try_for_a_429():
    # urllib3 inside the SDK sends such a 429 once more on its own.
    def resends(client, status):
        retry = client._session.get_adapter("https://").max_retries
        return retry.is_retry("GET", status, has_retry_after=True)

    ours = build_smartsheet_client("fake-token")
    assert resends(smartsheet.Smartsheet("fake-token"), 429)
    assert not resends(ours, 429)
    assert resends(ours, 503)


def test_429_waits_count_towards_max_total_sleep():
    # Graphify review (PR #466): two 60s waits, then a 503. The wait is
    # already past the 90s ceiling, so no new attempt starts.
    limited = _error_reply(429, 4003)
    down = (503, "text/html", b"<html>unavailable</html>")
    client, requested = _client_with_replies([limited, limited, down])
    clock = _FakeClock()
    with mock.patch("smartsheet.smartsheet.time", clock), \
            mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
    assert len(requested) == 3
    slept.assert_not_called()


def test_one_429_wait_still_leaves_room_for_a_retry():
    # The waits of an earlier call on this thread do not count either.
    limited = _error_reply(429, 4003)
    down = (503, "text/html", b"<html>unavailable</html>")
    ok = _target_sheet_reply()
    client, requested = _client_with_replies(
        [limited, down, ok, limited, down, ok])
    with mock.patch("smartsheet.smartsheet.time", _FakeClock()), \
            mock.patch("pipeline.retry.time.sleep") as slept:
        for _ in range(2):
            result = smartsheet_call_with_retry(client.Sheets.get_sheet, 1)
            assert result.version == 3
    assert len(requested) == 6
    assert slept.call_count == 2


def test_real_sdk_4004_keeps_the_sdk_default_backoff():
    backoff = RateLimitAwareBackoff()
    client, requested = _client_with_replies(
        [_error_reply(500, 4004), _target_sheet_reply()],
        backoff=backoff)
    clock = _FakeClock()
    with mock.patch("smartsheet.smartsheet.time", clock):
        client.Sheets.get_sheet(1)
    assert len(requested) == 2
    assert 2.0 <= clock.sleeps[0] <= 3.0
    assert backoff.rate_limit_hits == 0


def test_real_sdk_upload_retried_after_429_resends_the_whole_file(tmp_path):
    workbook = tmp_path / "x.xlsx"
    workbook.write_bytes(b"workbook-bytes")
    ok = json.dumps({"message": "SUCCESS", "resultCode": 0, "result": {
        "id": 7, "name": "x.xlsx"}}).encode()
    client, _ = _client_with_replies(
        [_error_reply(429, 4003), (200, "application/json", ok)])
    bodies = client._session.get_adapter("https://").bodies
    with mock.patch("smartsheet.smartsheet.time", _FakeClock()), \
            open(workbook, "rb") as file:
        result = client.Attachments.attach_file_to_row(
            1, 2, ("x.xlsx", file, "application/octet-stream"))
    assert result.data.id == 7
    assert len(bodies) == 2
    assert b"workbook-bytes" in bodies[0]
    assert bodies[0] == bodies[1]


def test_retries_unexpected_request_error_sdk_transport_wrapper():
    # Regression: the SDK wraps real connection/timeout drops as
    # UnexpectedRequestError, whose class name matches none of the network
    # tags — so this MUST be retried by type, not by name-substring.
    func = mock.Mock(side_effect=[_unexpected_request_error(), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_retries_http_error_ssl_wrapper():
    func = mock.Mock(side_effect=[_http_error_ssl(), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_non_transient_value_error_raises_immediately():
    func = mock.Mock(side_effect=ValueError("programming error"))
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ValueError):
            smartsheet_call_with_retry(func, max_attempts=4)
    func.assert_called_once()
    slept.assert_not_called()


def test_permanent_api_code_raises_immediately_without_retry():
    # 1006 (not found) is permanent — retrying would only burn the budget.
    func = mock.Mock(side_effect=_api_error(1006, "not found"))
    with mock.patch("pipeline.retry.time.sleep") as slept:
        with pytest.raises(ss_exc.ApiError):
            smartsheet_call_with_retry(func, max_attempts=4)
    func.assert_called_once()
    slept.assert_not_called()


def test_network_error_matched_by_class_name_is_retried():
    func = mock.Mock(side_effect=[_NamedTransient(), "ok"])
    with mock.patch("pipeline.retry.time.sleep") as slept:
        result = smartsheet_call_with_retry(func, max_attempts=4)
    assert result == "ok"
    assert func.call_count == 2
    slept.assert_called_once()


def test_max_total_sleep_caps_cumulative_backoff():
    func = mock.Mock(side_effect=_api_error(4000))
    with mock.patch("pipeline.retry.time.sleep") as slept, \
            mock.patch("pipeline.retry.random.uniform", return_value=0.5):
        with pytest.raises(ss_exc.ApiError):
            # max_attempts is generous; the sleep budget is the real cap.
            smartsheet_call_with_retry(func, max_attempts=20,
                                       max_total_sleep=10.0)
    # Transient backoff = 2**(n-1)+jitter (0.5 here) → 1.5, 2.5, 4.5
    # (cum 8.5); the next 8.5 would exceed 10.0, so it raises after
    # exactly 3 sleeps.
    assert [c.args[0] for c in slept.call_args_list] == [1.5, 2.5, 4.5]
