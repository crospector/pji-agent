"""
Validator — Call /v2 validation endpoints to verify journey evidence.

Heavyweight (Lille + anomaly re-tests):
  - POST /v2/validate
  - POST /v2/verify
  - POST /v2/validate/dynamodb
  - POST /v2/verify/dynamodb
  ALL must pass.

Lightweight (other 479 locations):
  - POST /v2/verify/dynamodb only
  Must pass.

Retry on transient failures (5xx, timeouts).
"""

import logging
import time
from typing import Optional

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    VERIFY_BASE_URL,
    VERIFY_ENDPOINTS_HEAVY,
    VERIFY_ENDPOINTS_LIGHT,
    VERIFY_TIMEOUT_S,
    VERIFY_RETRIES,
)

logger = logging.getLogger("journey.validator")


class ValidationResult:
    """Result of validating a journey against /v2 endpoints."""

    def __init__(self):
        self.results: dict[str, dict] = {}  # endpoint → {passed, status_code, response_body, error}
        self.all_passed: bool = False

    def add_result(self, endpoint: str, passed: bool, status_code: int = 0,
                   response_body: str = "", error: str = ""):
        self.results[endpoint] = {
            "passed": passed,
            "status_code": status_code,
            "response_body": response_body[:500],
            "error": error,
        }

    def compute_overall(self):
        """Compute whether ALL endpoints passed."""
        if not self.results:
            self.all_passed = False
        else:
            self.all_passed = all(r["passed"] for r in self.results.values())

    def __repr__(self):
        passed = "PASS" if self.all_passed else "FAIL"
        details = ", ".join(
            f"{ep}: {'✓' if r['passed'] else '✗'}"
            for ep, r in self.results.items()
        )
        return f"ValidationResult({passed}: {details})"


class Validator:
    """
    Validates journey evidence against /v2 verification endpoints.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout_s: Optional[int] = None,
        retries: Optional[int] = None,
    ):
        self.base_url = (base_url or VERIFY_BASE_URL).rstrip("/")
        self.timeout_s = timeout_s or VERIFY_TIMEOUT_S
        self.retries = retries or VERIFY_RETRIES

    def validate_heavy(self, s3_uri: str) -> ValidationResult:
        """
        Full validation — call ALL 4 /v2 endpoints in parallel.
        Used for Lille (heavyweight) and anomaly re-tests.
        ALL endpoints must pass.
        """
        result = ValidationResult()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(self._call_endpoint, ep, s3_uri, result): ep
                for ep in VERIFY_ENDPOINTS_HEAVY
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    logger.error(f"Validation thread error: {e}")
        result.compute_overall()
        logger.info(f"Heavy validation for {s3_uri}: {result}")
        return result

    def validate_light(self, s3_uri: str) -> ValidationResult:
        """
        Light validation — call only /v2/verify/dynamodb.
        Used for non-Lille locations.
        """
        result = ValidationResult()
        for endpoint in VERIFY_ENDPOINTS_LIGHT:
            self._call_endpoint(endpoint, s3_uri, result)
        result.compute_overall()
        logger.info(f"Light validation for {s3_uri}: {result}")
        return result

    def _call_endpoint(self, endpoint: str, s3_uri: str, result: ValidationResult):
        """Call a single verification endpoint with retries."""
        url = f"{self.base_url}{endpoint}"
        body = {"s3_uri": s3_uri}

        for attempt in range(1, self.retries + 1):
            try:
                resp = requests.post(url, json=body, timeout=self.timeout_s)

                if resp.status_code == 200:
                    # Check response body for pass/fail
                    try:
                        resp_json = resp.json()
                        passed = resp_json.get("status") != "failed"
                    except Exception:
                        passed = True

                    result.add_result(
                        endpoint, passed=passed,
                        status_code=resp.status_code,
                        response_body=resp.text,
                    )
                    return

                elif resp.status_code >= 500:
                    # Transient failure — retry
                    logger.warning(
                        f"Endpoint {endpoint} returned {resp.status_code} "
                        f"(attempt {attempt}/{self.retries})"
                    )
                    if attempt < self.retries:
                        time.sleep(2 ** attempt)  # Exponential backoff
                        continue
                    else:
                        result.add_result(
                            endpoint, passed=False,
                            status_code=resp.status_code,
                            response_body=resp.text,
                            error=f"Server error after {self.retries} retries",
                        )
                        return

                else:
                    # Client error (4xx) — no retry
                    result.add_result(
                        endpoint, passed=False,
                        status_code=resp.status_code,
                        response_body=resp.text,
                        error=f"Client error: {resp.status_code}",
                    )
                    return

            except requests.Timeout:
                logger.warning(
                    f"Endpoint {endpoint} timed out (attempt {attempt}/{self.retries})"
                )
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                else:
                    result.add_result(
                        endpoint, passed=False,
                        error=f"Timeout after {self.retries} retries",
                    )
                    return

            except requests.ConnectionError as e:
                logger.warning(
                    f"Endpoint {endpoint} connection error: {e} "
                    f"(attempt {attempt}/{self.retries})"
                )
                if attempt < self.retries:
                    time.sleep(2 ** attempt)
                    continue
                else:
                    result.add_result(
                        endpoint, passed=False,
                        error=f"Connection error after {self.retries} retries: {e}",
                    )
                    return

            except Exception as e:
                result.add_result(
                    endpoint, passed=False,
                    error=f"Unexpected error: {e}",
                )
                return
