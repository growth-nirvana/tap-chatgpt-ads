"""REQUEST FAILED lines: what a failed request says, in fixed shapes only."""

from __future__ import annotations

import json
import logging
from datetime import date

import pytest
import requests
from singer_sdk.exceptions import FatalAPIError

from tap_chatgpt_ads.client import request_failure
from tap_chatgpt_ads.streams import AdPerformanceStream
from tap_chatgpt_ads.tap import TapChatGPTAds

KEY = "sk-test-not-a-real-key"


def _response(
    status: int, body: object, url: str = "https://api.ads.openai.com/v1/ad_account"
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()  # ruff: ignore[private-member-access]
    response.url = url
    response.reason = "Unauthorized" if status == 401 else "Error"
    return response


def test_request_failure_keeps_code_never_message() -> None:
    response = _response(
        401, {"error": {"code": "invalid_api_key", "message": f"Incorrect key {KEY}"}}
    )
    detail = request_failure(
        response,
        stream="ad_performance",
        account_id="adacct_1",
        window=(date(2026, 11, 1), date(2026, 11, 7)),
    )
    assert detail == {
        "tap": "tap-chatgpt-ads",
        "stream": "ad_performance",
        "status": 401,
        "account_id": "adacct_1",
        "start_date": "2026-11-01",
        "end_date": "2026-11-07",
        "error": "invalid_api_key",
    }
    assert KEY not in json.dumps(detail)


def test_request_failure_without_json_body() -> None:
    response = requests.Response()
    response.status_code = 500
    response._content = b"<html>oops</html>"  # ruff: ignore[private-member-access]
    assert request_failure(response, stream="ad_conversion_events") == {
        "tap": "tap-chatgpt-ads",
        "stream": "ad_conversion_events",
        "status": 500,
    }


def test_request_failure_drops_codes_of_unexpected_shape() -> None:
    response = _response(400, {"error": {"code": "has spaces and a key " + KEY}})
    assert "error" not in request_failure(response, stream="ad_performance")


def test_validate_response_logs_request_failed_then_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tap = TapChatGPTAds(config={"api_key": KEY, "start_date": "2026-11-01"}, validate_config=False)
    stream = tap.streams["ad_performance"]
    assert isinstance(stream, AdPerformanceStream)
    stream._account = {"id": "adacct_9"}  # ruff: ignore[private-member-access]
    response = _response(401, {"error": {"code": "invalid_api_key", "message": KEY}})
    with caplog.at_level(logging.ERROR), pytest.raises(FatalAPIError):
        stream.validate_response(response)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("REQUEST FAILED ")]
    assert len(lines) == 1
    detail = json.loads(lines[0].removeprefix("REQUEST FAILED "))
    assert detail["status"] == 401
    assert detail["account_id"] == "adacct_9"
    assert detail["error"] == "invalid_api_key"
    assert all(KEY not in r.getMessage() for r in caplog.records)
