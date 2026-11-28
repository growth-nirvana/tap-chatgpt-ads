"""REST client for the ChatGPT Ads API."""

from __future__ import annotations

import json
import re
import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from singer_sdk.authenticators import BearerTokenAuthenticator
from singer_sdk.exceptions import FatalAPIError, RetriableAPIError
from singer_sdk.pagination import BaseAPIPaginator
from singer_sdk.streams import RESTStream

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override

if TYPE_CHECKING:
    from collections.abc import Iterator

    import requests
    from singer_sdk.streams.rest import HTTPRequest, PageContext


TAP_NAME = "tap-chatgpt-ads"
# What a REQUEST FAILED line may carry from the API's error body: its code or type, never its
# message (which can repeat what was sent).
_ERROR_CODE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")


def request_failure(
    response: requests.Response,
    *,
    stream: str,
    account_id: str | None = None,
    window: tuple[Any, Any] | None = None,
) -> dict[str, Any]:
    """The fields of one REQUEST FAILED line: which request failed and what the API returned.

    Only fixed shapes: the tap, stream, account id, HTTP status, the window's dates and the
    error's code. Never the key, the URL's query or the error message.

    Args:
        response: The failed response.
        stream: The stream that sent the request.
        account_id: The ad account, once known.
        window: The (since, until) dates being requested, if any.

    Returns:
        The line's fields.
    """
    out: dict[str, Any] = {"tap": TAP_NAME, "stream": stream, "status": response.status_code}
    if account_id:
        out["account_id"] = str(account_id)
    if window and window[0] and window[1]:
        out["start_date"] = str(window[0])
        out["end_date"] = str(window[1])
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        code = error.get("code") or error.get("type")
        if isinstance(code, str) and _ERROR_CODE.match(code):
            out["error"] = code
    return out


class InsightsCursorPaginator(BaseAPIPaginator[str | None]):
    """Page Insights and list endpoints with ``after`` / ``last_id``."""

    def __init__(self) -> None:
        """Start at the first page."""
        super().__init__(start_value=None)

    @override
    def get_next(self, response: requests.Response) -> str | None:
        """Return the next cursor when another page exists.

        Args:
            response: The latest API response.

        Returns:
            ``last_id`` when ``has_more`` is true, otherwise None.
        """
        payload = response.json()
        if not payload.get("has_more"):
            return None
        last_id = payload.get("last_id")
        if not last_id:
            return None
        return str(last_id)


class ChatGPTAdsStream(RESTStream[str | None]):
    """Base stream for https://api.ads.openai.com."""

    records_jsonpath = "$.data[*]"
    page_size = 500
    # Campaign, ad group, and ad list endpoints reject limits above 500.
    list_page_size = 500

    @override
    @property
    def url_base(self) -> str:
        """API root, without a trailing slash."""
        configured = self.config.get("api_url") or "https://api.ads.openai.com/v1"
        return str(configured).rstrip("/")

    @override
    @property
    def authenticator(self) -> BearerTokenAuthenticator:
        """Bearer token from the ad-account API key."""
        return BearerTokenAuthenticator(token=self.config["api_key"])

    @override
    @property
    def http_headers(self) -> dict[str, str]:
        """Optional User-Agent override."""
        user_agent = self.config.get("user_agent")
        if user_agent:
            return {"User-Agent": str(user_agent)}
        return {}

    @override
    def validate_response(self, response: requests.Response) -> None:
        """Raise for a failed response, after logging one REQUEST FAILED line about it.

        Args:
            response: The API response.

        Raises:
            FatalAPIError: The request failed for good.
            RetriableAPIError: The request may work when tried again.
        """
        try:
            super().validate_response(response)
        except (FatalAPIError, RetriableAPIError):
            account = getattr(self, "_account", None) or {}
            since, until = getattr(self, "_since", None), getattr(self, "_until", None)
            detail = request_failure(
                response,
                stream=self.name,
                account_id=account.get("id") if isinstance(account, dict) else None,
                window=(since, until),
            )
            # One line, no traceback: the runner reads the last REQUEST FAILED line.
            self.logger.error("REQUEST FAILED %s", json.dumps(detail, sort_keys=True))  # ruff: ignore[error-instead-of-exception]
            raise

    @override
    def get_new_paginator(self) -> InsightsCursorPaginator:
        """Create a cursor paginator for this request.

        Returns:
            A paginator that follows ``has_more`` and ``last_id``.
        """
        return InsightsCursorPaginator()

    def _request_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET one JSON document.

        Args:
            path: Path under the API root, without a leading slash.
            params: Query parameters.

        Returns:
            The parsed JSON object.

        Raises:
            TypeError: If the response body is not a JSON object.
        """
        url = urljoin(f"{self.url_base}/", path)
        response = self.requests_session.get(
            url,
            headers=self._authorized_headers(),
            params=params,
            timeout=self.timeout,
        )
        self.validate_response(response)
        payload = response.json()
        if not isinstance(payload, dict):
            message = f"Expected a JSON object from {path}"
            raise TypeError(message)
        return payload

    def _authorized_headers(self) -> dict[str, str]:
        """Headers for an authenticated API request.

        Returns:
            Request headers, including the bearer token when configured.
        """
        headers = dict(self.http_headers)
        authenticator = self.authenticator
        if authenticator is not None:
            headers.update(authenticator.auth_headers or {})
        return headers

    def post_response(self, path: str, body: dict[str, Any]) -> requests.Response:
        """POST a JSON body and return the raw response.

        Callers inspect 400 and 413 before ``validate_response``.

        Args:
            path: Path under the API root, without a leading slash.
            body: JSON request body.

        Returns:
            The HTTP response.
        """
        url = urljoin(f"{self.url_base}/", path)
        headers = self._authorized_headers()
        headers["Content-Type"] = "application/json"
        return self.requests_session.post(
            url,
            headers=headers,
            json=body,
            timeout=self.timeout,
        )

    def load_ads_by_id(self) -> dict[str, dict[str, Any]]:
        """List campaigns, ad groups, and ads for parent attributes.

        Returns:
            Mapping of ad id to campaign and ad group names and ids.
        """
        ads_by_id: dict[str, dict[str, Any]] = {}
        for campaign in self.paginate_list("campaigns"):
            campaign_id = campaign.get("id")
            if not campaign_id:
                continue
            for ad_group in self.paginate_list("ad_groups", {"campaign_id": campaign_id}):
                ad_group_id = ad_group.get("id")
                if not ad_group_id:
                    continue
                for ad in self.paginate_list("ads", {"ad_group_id": ad_group_id}):
                    ad_id = ad.get("id")
                    if not ad_id:
                        continue
                    ads_by_id[str(ad_id)] = {
                        "campaign_id": str(campaign_id),
                        "campaign_name": campaign.get("name"),
                        "ad_group_id": str(ad_group_id),
                        "ad_group_name": ad_group.get("name"),
                        "ad_name": ad.get("name"),
                    }
        self.logger.info("Loaded %s ads for hierarchy enrichment", len(ads_by_id))
        return ads_by_id

    def paginate_list(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield every object from a cursor-paginated list endpoint.

        Args:
            path: Path under the API root.
            params: Extra query parameters.

        Yields:
            Objects from each page's ``data`` array.
        """
        after: str | None = None
        while True:
            query = {"limit": self.list_page_size, **(params or {})}
            if after:
                query["after"] = after
            payload = self._request_json(path, query)
            data = payload.get("data") or []
            if isinstance(data, list):
                yield from data
            if not payload.get("has_more"):
                return
            last_id = payload.get("last_id")
            if not last_id:
                return
            after = str(last_id)

    @override
    def get_http_request(self, *, page: PageContext[Any]) -> HTTPRequest:
        """Build the HTTP request for one page.

        Args:
            page: Partition context and the next page token.

        Returns:
            The prepared request.
        """
        request = super().get_http_request(page=page)
        if page.next_page_token:
            request.params["after"] = page.next_page_token
        return request
