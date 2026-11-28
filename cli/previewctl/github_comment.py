from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

import httpx

COMMENT_MARKER = "<!-- previewctl-comment -->"
GITHUB_API_BASE = "https://api.github.com"


def render_comment_body(
    *,
    pr_number: int,
    status: Literal["live", "destroyed"],
    preview_url: str | None = None,
    git_sha: str | None = None,
    state_key: str | None = None,
    cost_label: str | None = None,
    timestamp_utc: str | None = None,
) -> str:
    ts = timestamp_utc or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    state_display = f"`{state_key}`" if state_key else f"`previews/pr-{pr_number}.tfstate`"

    if status == "live":
        url_display = preview_url or "N/A"
        health_display = f"{preview_url.rstrip('/')}/healthz" if preview_url else "N/A"
        sha_display = f"`{git_sha}`" if git_sha else "N/A"
        cost_display = cost_label or "N/A"
        return "\n".join(
            [
                COMMENT_MARKER,
                f"### Ephemeral Preview Environment (PR #{pr_number})",
                "",
                "| Field | Value |",
                "| :--- | :--- |",
                "| **Status** | Live |",
                f"| **Preview URL** | {url_display} |",
                f"| **Health Check** | {health_display} |",
                f"| **Verified Commit** | {sha_display} |",
                f"| **Est. Cost (Fargate + PR stack)** | {cost_display} |",
                f"| **Terraform State** | {state_display} |",
                f"| **Updated** | {ts} |",
            ]
        )

    return "\n".join(
        [
            COMMENT_MARKER,
            f"### Ephemeral Preview Environment (PR #{pr_number})",
            "",
            "| Field | Value |",
            "| :--- | :--- |",
            "| **Status** | Destroyed |",
            f"| **Terraform State** | {state_display} (removed) |",
            "| **Active AWS Cost** | $0.00/hr (ECS service & ALB rule removed) |",
            f"| **Updated** | {ts} |",
        ]
    )


def upsert_pr_comment(
    *,
    repo: str,
    pr_number: int,
    token: str,
    body: str,
    client: httpx.Client | None = None,
) -> tuple[str, int]:
    """Create or update the single previewctl comment on a Pull Request."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    list_url = f"{GITHUB_API_BASE}/repos/{repo}/issues/{pr_number}/comments"

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)

    try:
        resp = http.get(list_url, headers=headers, params={"per_page": 100})
        resp.raise_for_status()
        comments = resp.json()

        existing_id: int | None = None
        for comment in comments:
            if COMMENT_MARKER in str(comment.get("body", "")):
                existing_id = int(comment["id"])
                break

        if existing_id is not None:
            patch_url = f"{GITHUB_API_BASE}/repos/{repo}/issues/comments/{existing_id}"
            update_resp = http.patch(patch_url, headers=headers, json={"body": body})
            update_resp.raise_for_status()
            return ("updated", existing_id)

        create_resp = http.post(list_url, headers=headers, json={"body": body})
        create_resp.raise_for_status()
        return ("created", int(create_resp.json()["id"]))
    finally:
        if owns_client:
            http.close()