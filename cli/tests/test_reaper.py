from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx

from previewctl.github_comment import COMMENT_MARKER
from previewctl.reaper import (
    evaluate_orphan_reason,
    parse_pr_number_from_key,
    reap_orphaned_previews,
)


def test_parse_pr_number_ignores_tflock_and_other_keys() -> None:
    assert parse_pr_number_from_key("previews/pr-12.tfstate") == 12
    assert parse_pr_number_from_key("previews/pr-12.tfstate.tflock") is None
    assert parse_pr_number_from_key("base/terraform.tfstate") is None


def test_evaluate_orphan_reason_states_and_ttl() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)

    assert evaluate_orphan_reason(None, max_age_hours=72, now_utc=now) == "PR not found on GitHub"
    assert "closed" in (
        evaluate_orphan_reason({"state": "closed", "updated_at": "2026-11-28T11:00:00Z"}, max_age_hours=72, now_utc=now)
        or ""
    )
    assert (
        evaluate_orphan_reason({"state": "open", "updated_at": "2026-11-28T10:00:00Z"}, max_age_hours=72, now_utc=now)
        is None
    )
    stale_reason = evaluate_orphan_reason(
        {"state": "open", "updated_at": "2026-11-24T00:00:00Z"},
        max_age_hours=72,
        now_utc=now,
    )
    assert stale_reason is not None and "inactive" in stale_reason


def test_reap_orphaned_previews_dry_run_vs_live() -> None:
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    cmds_run: list[list[str]] = []

    def fake_run(args: list[str], cwd: Path | None) -> subprocess.CompletedProcess[str]:
        cmds_run.append(args)
        if args[:3] == ["aws", "s3api", "list-objects-v2"]:
            body = json.dumps(
                {
                    "Contents": [
                        {"Key": "previews/pr-1.tfstate"},
                        {"Key": "previews/pr-1.tfstate.tflock"},
                        {"Key": "previews/pr-2.tfstate"},
                    ]
                }
            )
            return subprocess.CompletedProcess(args, 0, stdout=body, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repo/pulls/1":
            return httpx.Response(200, json={"state": "closed", "updated_at": "2026-11-28T00:00:00Z"})
        if request.url.path == "/repos/owner/repo/pulls/2":
            return httpx.Response(200, json={"state": "open", "updated_at": "2026-11-28T11:00:00Z"})
        if request.url.path == "/repos/owner/repo/issues/1/comments":
            return httpx.Response(200, json=[{"id": 50, "body": f"{COMMENT_MARKER}\nlive"}])
        if request.url.path == "/repos/owner/repo/issues/comments/50" and request.method == "PATCH":
            return httpx.Response(200, json={"id": 50})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    # Dry-run: identifies PR #1 only, runs no terraform destroy
    dry_actions = reap_orphaned_previews(
        repo="owner/repo",
        bucket="tfstate-bucket",
        region="eu-west-1",
        token="tok",
        dry_run=True,
        now_utc=now,
        client=client,
        run_cmd=fake_run,
    )
    assert len(dry_actions) == 1
    assert dry_actions[0].pr_number == 1
    assert dry_actions[0].status == "dry-run"
    assert not any(c[0] == "terraform" for c in cmds_run)

    # Live run: destroys PR #1, removes state from S3, leaves active PR #2 untouched
    cmds_run.clear()
    live_actions = reap_orphaned_previews(
        repo="owner/repo",
        bucket="tfstate-bucket",
        region="eu-west-1",
        token="tok",
        dry_run=False,
        now_utc=now,
        client=client,
        run_cmd=fake_run,
    )
    assert len(live_actions) == 1
    assert live_actions[0].status == "reaped"
    assert any(c[:2] == ["terraform", "destroy"] for c in cmds_run)
    assert any(c[:3] == ["aws", "s3", "rm"] for c in cmds_run)