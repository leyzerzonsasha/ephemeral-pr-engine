from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from previewctl.cost import parse_infracost_json
from previewctl.github_comment import COMMENT_MARKER, render_comment_body, upsert_pr_comment
from previewctl.smoke import run_smoke_test


def test_smoke_test_retries_and_verifies_sha() -> None:
    calls = {"health": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pr-7/healthz":
            calls["health"] += 1
            if calls["health"] == 1:
                return httpx.Response(503, json={"status": "starting"})
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/pr-7/version":
            return httpx.Response(200, json={"pr_number": "7", "git_sha": "abc1234"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = run_smoke_test(
        base_url="http://alb.example.com/pr-7/",
        expected_sha="abc1234",
        retries=3,
        interval_seconds=0.0,
        client=client,
        sleep_fn=lambda _: None,
    )

    assert result.attempts == 2
    assert result.git_sha == "abc1234"


def test_smoke_test_fails_on_sha_mismatch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/healthz"):
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path.endswith("/version"):
            return httpx.Response(200, json={"pr_number": "7", "git_sha": "old9999"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError, match="SHA mismatch"):
        run_smoke_test(
            base_url="http://alb.example.com/pr-7",
            expected_sha="new1234",
            retries=2,
            interval_seconds=0.0,
            client=client,
            sleep_fn=lambda _: None,
        )


def test_parse_infracost_json_valid_and_missing(tmp_path: Path) -> None:
    missing = parse_infracost_json(tmp_path / "does-not-exist.json")
    assert missing.monthly_usd is None
    assert "N/A" in missing.label

    sample = tmp_path / "infracost.json"
    sample.write_text(json.dumps({"totalMonthlyCost": "9.125"}), encoding="utf-8")
    parsed = parse_infracost_json(sample)
    assert parsed.monthly_usd == pytest.approx(9.125)
    assert parsed.hourly_usd == pytest.approx(9.125 / 730.0)
    assert "$9.12/mo" in parsed.label or "$9.13/mo" in parsed.label


def test_upsert_pr_comment_creates_when_missing() -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": 11, "body": "unrelated comment"}])
        if request.method == "POST":
            return httpx.Response(201, json={"id": 42})
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    body = render_comment_body(
        pr_number=2,
        status="live",
        preview_url="http://alb.example.com/pr-2/",
        git_sha="deadbee",
        cost_label="~$9.00/mo (~$0.0123/hr while active)",
    )
    action, comment_id = upsert_pr_comment(
        repo="owner/repo",
        pr_number=2,
        token="test-token",
        body=body,
        client=client,
    )

    assert action == "created"
    assert comment_id == 42
    assert COMMENT_MARKER in body
    assert requests_seen == [
        ("GET", "/repos/owner/repo/issues/2/comments"),
        ("POST", "/repos/owner/repo/issues/2/comments"),
    ]


def test_upsert_pr_comment_updates_existing_marker_in_place() -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(
                200,
                json=[{"id": 99, "body": f"{COMMENT_MARKER}\nold table"}],
            )
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": 99})
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    body = render_comment_body(pr_number=2, status="destroyed")
    action, comment_id = upsert_pr_comment(
        repo="owner/repo",
        pr_number=2,
        token="test-token",
        body=body,
        client=client,
    )

    assert action == "updated"
    assert comment_id == 99
    assert "Destroyed" in body
    assert requests_seen == [
        ("GET", "/repos/owner/repo/issues/2/comments"),
        ("PATCH", "/repos/owner/repo/issues/comments/99"),
    ]