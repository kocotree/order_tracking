"""Bounded retries for read-only Feishu order requests and tenant authentication."""

import logging
import math
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def request_json(
    client: httpx.Client,
    path: str,
    *,
    authenticate: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    stage = "auth" if authenticate else path.rsplit("/", 1)[-1]
    if stage not in {"auth", "fields", "records"}:
        stage = "record"
    for attempt in range(3):
        response: httpx.Response | None = None
        failure: httpx.HTTPError | None = None
        payload: dict[str, Any] = {}
        status: int | None = None
        code: int | None = None
        try:
            request = client.post if authenticate else client.get
            response = request(path, **kwargs)
            status = getattr(response, "status_code", 200)
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("feishu_response_not_object")
            payload = body
            value = payload.get("code")
            code = value if type(value) is int else None
            if code == 0:
                return payload
            retryable = code in {99991400, 1254290, 1255040, 1255001, 1254607}
        except httpx.HTTPError as error:
            failure = error
            if isinstance(error, httpx.HTTPStatusError):
                try:
                    body = error.response.json()
                    value = body.get("code") if isinstance(body, dict) else None
                    code = value if type(value) is int else None
                except ValueError:
                    pass
            retryable = isinstance(
                error,
                (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ),
            ) or (
                isinstance(error, httpx.HTTPStatusError)
                and (
                    error.response.status_code in {408, 429, 500, 502, 503, 504}
                    or (error.response.status_code == 400 and code in {99991400, 1254607})
                )
            )
        delay = float(2**attempt)
        if response is not None:
            retry_after = getattr(response, "headers", {}).get("Retry-After")
            if retry_after is not None:
                try:
                    seconds = float(retry_after)
                except ValueError:
                    try:
                        deadline = parsedate_to_datetime(retry_after)
                        if deadline.tzinfo is None:
                            deadline = deadline.replace(tzinfo=UTC)
                        seconds = (deadline - datetime.now(UTC)).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        seconds = 0.0
                if math.isfinite(seconds) and seconds >= 0:
                    delay = max(delay, seconds)
        will_retry = retryable and attempt < 2 and delay <= 30
        logger.warning(
            "feishu_order_read stage=%s attempt=%s http_status=%s feishu_code=%s retry=%s error=%s",
            stage,
            attempt + 1,
            status,
            code,
            will_retry,
            type(failure).__name__ if failure else "business_error",
        )
        if not will_retry:
            if failure is not None:
                raise failure
            return payload
        time.sleep(delay)
    raise AssertionError("unreachable")
