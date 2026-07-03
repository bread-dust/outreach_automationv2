"""Shared HTTP helpers — retry logic for AI API calls."""

import logging
import time

import requests

logger = logging.getLogger(__name__)

# Status codes that are never worth retrying (config / auth / client errors)
_NO_RETRY_STATUSES = {400, 401, 403, 404, 405, 409, 422}

# Status codes that indicate transient server-side issues
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def post_with_retry(
    url: str,
    *,
    headers: dict | None = None,
    json: dict | None = None,
    timeout: int | float = 120,
    max_retries: int = 3,
    backoff_base: float = 2.0,
) -> requests.Response:
    """POST with exponential-backoff retry for transient errors.

    Retries on: timeout, connection error, 429, 5xx.
    Does NOT retry on: 400, 401, 403, 404, 422 (config/auth/client errors).

    Returns the successful Response, or raises the last exception on exhaustion.
    """
    last_exc: Exception | None = None

    for attempt in range(max_retries):
        is_last = attempt == max_retries - 1
        try:
            resp = requests.post(url, headers=headers, json=json, timeout=timeout)

            # Permanent client error — raise immediately, no retry
            if resp.status_code in _NO_RETRY_STATUSES:
                resp.raise_for_status()

            # Retryable server error
            if resp.status_code in _RETRYABLE_STATUSES:
                last_exc = requests.HTTPError(
                    f"{resp.status_code} {resp.reason}", response=resp,
                )
                if is_last:
                    break
                wait = backoff_base ** attempt
                logger.warning(
                    "HTTP %d from %s (attempt %d/%d), retrying in %.1fs",
                    resp.status_code, url, attempt + 1, max_retries, wait,
                )
                time.sleep(wait)
                continue

            # Any other status — treat as success (caller can inspect)
            resp.raise_for_status()
            return resp

        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            if is_last:
                break
            wait = backoff_base ** attempt
            logger.warning(
                "%s for %s (attempt %d/%d), retrying in %.1fs",
                type(e).__name__, url, attempt + 1, max_retries, wait,
            )
            time.sleep(wait)

    # All retries exhausted
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"post_with_retry: all {max_retries} attempts failed")
