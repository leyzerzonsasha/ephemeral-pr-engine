from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, Optional

import typer

from previewctl.cost import parse_infracost_json
from previewctl.github_comment import render_comment_body, upsert_pr_comment
from previewctl.smoke import run_smoke_test

app = typer.Typer(help="Automation CLI for ephemeral-pr-engine.")


@app.command("smoke-test")
def smoke_test_cmd(
    base_url: str = typer.Option(..., "--base-url", help="Preview base URL, e.g. http://<alb>/pr-1"),
    expected_sha: str = typer.Option(..., "--expected-sha", help="Expected git SHA returned by /version"),
    retries: int = typer.Option(12, "--retries", min=1, help="Max polling attempts"),
    interval: float = typer.Option(10.0, "--interval", min=0.0, help="Seconds between retries"),
) -> None:
    """Verify /healthz returns 200 and /version serves the expected git SHA."""
    try:
        result = run_smoke_test(
            base_url=base_url,
            expected_sha=expected_sha,
            retries=retries,
            interval_seconds=interval,
        )
    except RuntimeError as exc:
        typer.secho(f"[FAIL] {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    typer.secho(
        f"[PASS] {result.health_url} healthy and {result.version_url} verified SHA '{result.git_sha}' "
        f"(attempt {result.attempts}).",
        fg=typer.colors.GREEN,
    )


@app.command("comment")
def comment_cmd(
    repo: str = typer.Option(..., "--repo", help="GitHub repo in owner/name format"),
    pr_number: int = typer.Option(..., "--pr-number", min=1, help="Pull Request number"),
    status: Literal["live", "destroyed"] = typer.Option(..., "--status", help="Preview lifecycle state"),
    preview_url: Optional[str] = typer.Option(None, "--preview-url", help="Live preview URL"),
    git_sha: Optional[str] = typer.Option(None, "--git-sha", help="Deployed commit SHA"),
    state_key: Optional[str] = typer.Option(None, "--state-key", help="S3 Terraform state key"),
    cost_json: Optional[Path] = typer.Option(None, "--cost-json", help="Path to Infracost JSON breakdown"),
    token: Optional[str] = typer.Option(
        None,
        "--token",
        envvar="GITHUB_TOKEN",
        help="GitHub token (defaults to GITHUB_TOKEN env var)",
    ),
) -> None:
    """Create or update the single idempotent PR preview status comment."""
    resolved_token = token or os.getenv("GH_TOKEN")
    if not resolved_token:
        typer.secho("Missing GitHub token: pass --token or set GITHUB_TOKEN.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    cost_summary = parse_infracost_json(cost_json) if status == "live" else None
    body = render_comment_body(
        pr_number=pr_number,
        status=status,
        preview_url=preview_url,
        git_sha=git_sha,
        state_key=state_key,
        cost_label=cost_summary.label if cost_summary else None,
    )

    action, comment_id = upsert_pr_comment(
        repo=repo,
        pr_number=pr_number,
        token=resolved_token,
        body=body,
    )
    typer.secho(f"[PASS] PR #{pr_number} comment {action} (id={comment_id}).", fg=typer.colors.GREEN)


if __name__ == "__main__":
    app()