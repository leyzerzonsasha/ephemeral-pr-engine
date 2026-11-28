from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

import httpx


@dataclass(frozen=True)
class SmokeResult:
    health_url: str
    version_url: str
    attempts: int
    git_sha: str


def run_smoke_test(
    base_url: str,
    expected_sha: str,
    *,
    retries: int = 12,
    interval_seconds: float = 10.0,
    timeout_seconds: float = 10.0,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SmokeResult:
    """Poll /healthz and /version until healthy and serving expected_sha."""
    normalized = base_url.rstrip("/")
    health_url = f"{normalized}/healthz"
    version_url = f"{normalized}/version"
    expected_short = expected_sha.strip()

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_seconds)
    last_error = "no attempts executed"

    try:
        for attempt in range(1, retries + 1):
            try:
                health_resp = http.get(health_url)
                if health_resp.status_code != 200:
                    last_error = f"GET {health_url} returned HTTP {health_resp.status_code}"
                else:
                    ver_resp = http.get(version_url)
                    if ver_resp.status_code != 200:
                        last_error = f"GET {version_url} returned HTTP {ver_resp.status_code}"
                    else:
                        payload = ver_resp.json()
                        actual_sha = str(payload.get("git_sha", "")).strip()
                        if actual_sha and (
                            actual_sha.startswith(expected_short)
                            or expected_short.startswith(actual_sha)
                        ):
                            return SmokeResult(
                                health_url=health_url,
                                version_url=version_url,
                                attempts=attempt,
                                git_sha=actual_sha,
                            )
                        last_error = (
                            f"SHA mismatch at {version_url}: "
                            f"expected '{expected_short}', got '{actual_sha or '<missing>'}'"
                        )
            except (httpx.HTTPError, ValueError) as exc:
                last_error = f"request error: {exc}"

            if attempt < retries:
                sleep_fn(interval_seconds)

        raise RuntimeError(
            f"Smoke test failed after {retries} attempts. Last error: {last_error}"
        )
    finally:
        if owns_client:
            http.close()