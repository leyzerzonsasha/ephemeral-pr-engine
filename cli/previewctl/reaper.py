from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from previewctl.github_comment import (
    GITHUB_API_BASE,
    render_comment_body,
    upsert_pr_comment,
)

STATE_KEY_RE = re.compile(r"^previews/pr-(\d+)\.tfstate$")


@dataclass(frozen=True)
class ReapAction:
    pr_number: int
    state_key: str
    reason: str
    status: str  # "dry-run" | "reaped" | "failed"
    detail: str = ""


CommandRunner = Callable[[list[str], Path | None], subprocess.CompletedProcess[str]]


def default_run_cmd(
    args: list[str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(args)}\n{err}")
    return result


def parse_pr_number_from_key(key: str) -> int | None:
    """Return PR number for previews/pr-<N>.tfstate; ignore .tflock or other keys."""
    match = STATE_KEY_RE.match(key)
    return int(match.group(1)) if match else None


def list_preview_state_keys(
    *,
    bucket: str,
    region: str,
    run_cmd: CommandRunner = default_run_cmd,
) -> list[str]:
    """List all per-PR Terraform state keys stored under previews/ in S3."""
    res = run_cmd(
        [
            "aws",
            "s3api",
            "list-objects-v2",
            "--bucket",
            bucket,
            "--prefix",
            "previews/",
            "--region",
            region,
            "--output",
            "json",
        ],
        None,
    )
    payload = json.loads(res.stdout or "{}")
    contents = payload.get("Contents") or []
    return [str(obj["Key"]) for obj in contents if parse_pr_number_from_key(str(obj.get("Key", ""))) is not None]


def fetch_pr_info(
    *,
    repo: str,
    pr_number: int,
    token: str,
    client: httpx.Client,
) -> dict[str, Any] | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resp = client.get(
        f"{GITHUB_API_BASE}/repos/{repo}/pulls/{pr_number}",
        headers=headers,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return dict(resp.json())


def evaluate_orphan_reason(
    pr_info: dict[str, Any] | None,
    *,
    max_age_hours: float,
    now_utc: datetime | None = None,
) -> str | None:
    """Return a human-readable reap reason if orphaned/stale, or None if active."""
    if pr_info is None:
        return "PR not found on GitHub"

    state = str(pr_info.get("state", "")).lower()
    if state == "closed":
        return "PR is closed (missed teardown)"

    updated_raw = pr_info.get("updated_at")
    if updated_raw and max_age_hours > 0:
        now = now_utc or datetime.now(timezone.utc)
        updated_at = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
        age_hours = (now - updated_at).total_seconds() / 3600.0
        if age_hours > max_age_hours:
            return f"PR inactive for {age_hours:.1f}h (TTL {max_age_hours:g}h)"

    return None


def destroy_preview_stack(
    *,
    pr_number: int,
    state_key: str,
    bucket: str,
    region: str,
    tf_dir: Path,
    run_cmd: CommandRunner = default_run_cmd,
) -> None:
    """Run terraform init + destroy for a single PR state key and remove it from S3."""
    run_cmd(
        [
            "terraform",
            "init",
            "-reconfigure",
            "-input=false",
            f"-backend-config=bucket={bucket}",
            f"-backend-config=key={state_key}",
            f"-backend-config=region={region}",
        ],
        tf_dir,
    )
    run_cmd(
        [
            "terraform",
            "destroy",
            "-auto-approve",
            "-input=false",
            f"-var=aws_region={region}",
            f"-var=tfstate_bucket={bucket}",
            f"-var=pr_number={pr_number}",
            "-var=image_uri=unused",
            "-var=git_sha=unused",
        ],
        tf_dir,
    )
    run_cmd(
        ["aws", "s3", "rm", f"s3://{bucket}/{state_key}", "--region", region],
        None,
    )


def reap_orphaned_previews(
    *,
    repo: str,
    bucket: str,
    region: str,
    token: str,
    tf_dir: Path = Path("infra/preview"),
    max_age_hours: float = 72.0,
    dry_run: bool = False,
    now_utc: datetime | None = None,
    client: httpx.Client | None = None,
    run_cmd: CommandRunner = default_run_cmd,
) -> list[ReapAction]:
    """Identify and tear down orphaned or TTL-expired PR preview environments."""
    state_keys = list_preview_state_keys(bucket=bucket, region=region, run_cmd=run_cmd)
    if not state_keys:
        return []

    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    actions: list[ReapAction] = []

    try:
        for state_key in state_keys:
            pr_number = parse_pr_number_from_key(state_key)
            if pr_number is None:
                continue

            pr_info = fetch_pr_info(
                repo=repo,
                pr_number=pr_number,
                token=token,
                client=http,
            )
            reason = evaluate_orphan_reason(
                pr_info,
                max_age_hours=max_age_hours,
                now_utc=now_utc,
            )
            if reason is None:
                continue

            if dry_run:
                actions.append(
                    ReapAction(
                        pr_number=pr_number,
                        state_key=state_key,
                        reason=reason,
                        status="dry-run",
                    )
                )
                continue

            try:
                destroy_preview_stack(
                    pr_number=pr_number,
                    state_key=state_key,
                    bucket=bucket,
                    region=region,
                    tf_dir=tf_dir,
                    run_cmd=run_cmd,
                )
                if pr_info is not None:
                    body = render_comment_body(
                        pr_number=pr_number,
                        status="destroyed",
                        state_key=state_key,
                    )
                    upsert_pr_comment(
                        repo=repo,
                        pr_number=pr_number,
                        token=token,
                        body=body,
                        client=http,
                    )
                actions.append(
                    ReapAction(
                        pr_number=pr_number,
                        state_key=state_key,
                        reason=reason,
                        status="reaped",
                    )
                )
            except Exception as exc:
                actions.append(
                    ReapAction(
                        pr_number=pr_number,
                        state_key=state_key,
                        reason=reason,
                        status="failed",
                        detail=str(exc),
                    )
                )
        return actions
    finally:
        if owns_client:
            http.close()