#!/usr/bin/env python3
"""
End-to-end Block 3 verification for ephemeral-pr-engine.

Stages:
  1. Creates a feature branch with Commit 1 (touching both cli/ and sample-app/
     so both 'CI CLI Tests' and 'PR Preview Up' trigger), opens a PR, verifies
     both workflows pass, and confirms a single Markdown status table comment is posted.
  2. Pushes Commit 2 to the same branch, verifies 'PR Preview Up' passes, and
     confirms the existing comment updates IN-PLACE (same comment ID, new git_sha,
     still only one bot comment).
  3. Closes (or merges) the PR, verifies 'PR Preview Down' passes, and confirms
     the exact same comment ID flips to 'Destroyed'.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

COMMENT_MARKER = "<!-- previewctl-comment -->"
VERIFY_LINE_PREFIX = "# block3-e2e-verify:"


def run_cmd(
    args: list[str],
    *,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        text=True,
        capture_output=capture,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        detail = stderr or stdout or f"exit code {result.returncode}"
        raise RuntimeError(f"Command failed: {' '.join(args)}\n{detail}")
    return result


def gh_api_json(endpoint: str) -> Any:
    res = run_cmd(["gh", "api", endpoint])
    return json.loads(res.stdout)


def log_step(msg: str) -> None:
    print(f"\n=== {msg} ===", flush=True)


def log_pass(msg: str) -> None:
    print(f"[PASS] {msg}", flush=True)


def log_info(msg: str) -> None:
    print(f"[INFO] {msg}", flush=True)


def update_marker_line(file_path: Path, tag: str) -> None:
    """Append or replace a harmless trailing comment line using LF endings."""
    if not file_path.exists():
        raise FileNotFoundError(f"Expected repository file not found: {file_path}")

    raw = file_path.read_text(encoding="utf-8")
    lines = [
        line
        for line in raw.splitlines()
        if not line.startswith(VERIFY_LINE_PREFIX)
    ]
    lines.append(f"{VERIFY_LINE_PREFIX} {tag}")
    updated = "\n".join(lines) + "\n"
    file_path.write_bytes(updated.encode("utf-8"))


def get_preview_comments(repo: str, pr_number: int) -> list[dict[str, Any]]:
    comments = gh_api_json(f"repos/{repo}/issues/{pr_number}/comments?per_page=100")
    return [c for c in comments if COMMENT_MARKER in str(c.get("body", ""))]


def list_workflow_runs(repo: str, head_sha: str) -> list[dict[str, Any]]:
    data = gh_api_json(
        f"repos/{repo}/actions/runs?head_sha={head_sha}&event=pull_request&per_page=30"
    )
    return list(data.get("workflow_runs", []))


def wait_for_workflows(
    *,
    repo: str,
    head_sha: str,
    workflow_names: list[str],
    exclude_run_ids: set[int] | None = None,
    timeout_seconds: int = 900,
    poll_seconds: int = 10,
) -> dict[str, dict[str, Any]]:
    """Poll GitHub Actions until all named pull_request workflows complete successfully."""
    excluded = exclude_run_ids or set()
    deadline = time.monotonic() + timeout_seconds
    start = time.monotonic()
    last_summary = ""

    while time.monotonic() < deadline:
        runs = list_workflow_runs(repo, head_sha)
        latest_by_name: dict[str, dict[str, Any]] = {}

        # workflow_runs are returned newest-first; keep the newest non-excluded run per workflow
        for run in runs:
            name = run.get("name", "")
            run_id = int(run["id"])
            if name in workflow_names and run_id not in excluded and name not in latest_by_name:
                latest_by_name[name] = run

        parts: list[str] = []
        all_done = True
        for name in workflow_names:
            run = latest_by_name.get(name)
            if not run:
                parts.append(f"{name}=waiting")
                all_done = False
            else:
                status = run.get("status", "unknown")
                conclusion = run.get("conclusion")
                state = f"{status}/{conclusion}" if conclusion else status
                parts.append(f"{name}={state} (#{run['id']})")
                if status != "completed":
                    all_done = False

        summary = ", ".join(parts)
        elapsed = int(time.monotonic() - start)
        if summary != last_summary or elapsed % 30 < poll_seconds:
            log_info(f"[{elapsed:>3}s] {summary}")
            last_summary = summary

        if all_done:
            failed = [
                f"{name} (#{run['id']}): conclusion={run.get('conclusion')} -> {run.get('html_url')}"
                for name, run in latest_by_name.items()
                if run.get("conclusion") != "success"
            ]
            if failed:
                raise RuntimeError("Workflow(s) failed:\n  " + "\n  ".join(failed))
            return latest_by_name

        time.sleep(poll_seconds)

    raise TimeoutError(
        f"Timed out after {timeout_seconds}s waiting for {workflow_names} on {head_sha[:7]}."
    )


def assert_comment(
    *,
    repo: str,
    pr_number: int,
    expected_status: str,
    expected_sha: str | None = None,
    expected_comment_id: int | None = None,
) -> int:
    comments = get_preview_comments(repo, pr_number)
    if len(comments) != 1:
        raise AssertionError(
            f"Expected exactly 1 previewctl comment on PR #{pr_number}, found {len(comments)}."
        )

    comment = comments[0]
    comment_id = int(comment["id"])
    body = str(comment.get("body", ""))

    if expected_comment_id is not None and comment_id != expected_comment_id:
        raise AssertionError(
            f"Comment was NOT updated in-place! Expected ID {expected_comment_id}, got {comment_id}."
        )

    required_fragments = [
        "| Field | Value |",
        f"| **Status** | {expected_status} |",
    ]
    if expected_sha is not None:
        required_fragments.append(f"`{expected_sha}`")

    missing = [frag for frag in required_fragments if frag not in body]
    if missing:
        raise AssertionError(
            f"PR #{pr_number} comment (id={comment_id}) missing expected content: {missing}\n"
            f"--- Actual Comment Body ---\n{body}"
        )

    return comment_id


def preflight_checks(branch: str) -> str:
    log_step("0. Pre-flight checks")
    run_cmd(["git", "--version"])
    run_cmd(["gh", "auth", "status"])

    dirty = run_cmd(["git", "status", "--porcelain"]).stdout.strip()
    if dirty:
        raise RuntimeError(
            f"Working tree is not clean. Commit or stash changes first:\n{dirty}"
        )

    repo_meta = json.loads(run_cmd(["gh", "repo", "view", "--json", "nameWithOwner"]).stdout)
    repo = repo_meta["nameWithOwner"]
    log_pass(f"Authenticated for repository: {repo}")

    run_cmd(["git", "checkout", "main"])
    run_cmd(["git", "pull", "--ff-only"])

    # Fail fast if local branch already exists
    existing = run_cmd(["git", "branch", "--list", branch]).stdout.strip()
    if existing:
        raise RuntimeError(
            f"Local branch '{branch}' already exists. Delete it or pass --branch <new-name>."
        )

    return repo


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Block 3 PR preview lifecycle end-to-end.")
    parser.add_argument(
        "--branch",
        default="feat/block3-verify",
        help="Feature branch name to create (default: feat/block3-verify)",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Squash-merge the PR in stage 3 instead of closing it (default: close).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="Max seconds to wait per workflow stage (default: 900).",
    )
    parser.add_argument(
        "--poll",
        type=int,
        default=10,
        help="Polling interval in seconds (default: 10).",
    )
    args = parser.parse_args()

    cli_file = Path("cli/previewctl/__init__.py")
    app_file = Path("sample-app/main.py")
    repo = preflight_checks(args.branch)
    run_tag = time.strftime('%Y%m%d-%H%M%S', time.gmtime())

    # ------------------------------------------------------------------
    # Stage 1: Create branch, Commit 1, Open PR, verify CI + Up + Comment
    # ------------------------------------------------------------------
    log_step(f"1. Creating branch '{args.branch}', Commit 1, and opening PR")
    run_cmd(["git", "checkout", "-b", args.branch])

    # Touch both cli/ (triggers CI CLI Tests) and sample-app/ (new container image)
    update_marker_line(cli_file, f"{run_tag}-commit-1")
    update_marker_line(app_file, f"{run_tag}-commit-1")
    run_cmd(["git", "add", str(cli_file), str(app_file)])
    run_cmd(["git", "commit", "-m", "test(block3): verify CI CLI tests and initial PR preview"])
    sha1_full = run_cmd(["git", "rev-parse", "HEAD"]).stdout.strip()
    sha1_short = sha1_full[:7]

    run_cmd(["git", "push", "-u", "origin", args.branch])
    run_cmd(
        [
            "gh",
            "pr",
            "create",
            "--title",
            "test: verify Block 3 previewctl, Infracost, and idempotent comments",
            "--body",
            "Automated end-to-end verification for Block 3.",
            "--base",
            "main",
            "--head",
            args.branch,
        ]
    )

    pr_meta = json.loads(
        run_cmd(["gh", "pr", "view", args.branch, "--json", "number,url"]).stdout
    )
    pr_number = int(pr_meta["number"])
    pr_url = pr_meta["url"]
    log_pass(f"Opened PR #{pr_number} ({pr_url}) at commit {sha1_short}")

    log_info("Waiting for 'CI CLI Tests' and 'PR Preview Up' to pass...")
    wait_for_workflows(
        repo=repo,
        head_sha=sha1_full,
        workflow_names=["CI CLI Tests", "PR Preview Up"],
        timeout_seconds=args.timeout,
        poll_seconds=args.poll,
    )
    log_pass("Both 'CI CLI Tests' and 'PR Preview Up' passed for Commit 1.")

    comment_id = assert_comment(
        repo=repo,
        pr_number=pr_number,
        expected_status="Live",
        expected_sha=sha1_short,
    )
    log_pass(
        f"Verified single Markdown status table posted on PR #{pr_number} "
        f"(comment_id={comment_id}, git_sha={sha1_short})."
    )

    # ------------------------------------------------------------------
    # Stage 2: Push Commit 2, verify PR Preview Up & in-place update
    # ------------------------------------------------------------------
    log_step("2. Pushing Commit 2 and verifying in-place comment update")
    update_marker_line(app_file, f"{run_tag}-commit-2")
    run_cmd(["git", "add", str(app_file)])
    run_cmd(["git", "commit", "-m", "test(block3): verify idempotent in-place PR comment update"])
    sha2_full = run_cmd(["git", "rev-parse", "HEAD"]).stdout.strip()
    sha2_short = sha2_full[:7]
    run_cmd(["git", "push"])
    log_info(f"Pushed Commit 2 ({sha2_short}); waiting for 'PR Preview Up'...")

    wait_for_workflows(
        repo=repo,
        head_sha=sha2_full,
        workflow_names=["PR Preview Up"],
        timeout_seconds=args.timeout,
        poll_seconds=args.poll,
    )
    log_pass(f"'PR Preview Up' passed for Commit 2 ({sha2_short}).")

    assert_comment(
        repo=repo,
        pr_number=pr_number,
        expected_status="Live",
        expected_sha=sha2_short,
        expected_comment_id=comment_id,
    )
    log_pass(
        f"Verified comment updated IN-PLACE (still comment_id={comment_id}, "
        f"only 1 bot comment, git_sha={sha2_short})."
    )

    # ------------------------------------------------------------------
    # Stage 3: Close or merge PR, verify PR Preview Down & Destroyed status
    # ------------------------------------------------------------------
    action_label = "Merging" if args.merge else "Closing"
    log_step(f"3. {action_label} PR #{pr_number} and verifying teardown")

    # Record existing run IDs before closing to avoid any clock-skew ambiguity
    pre_close_ids = {int(r["id"]) for r in list_workflow_runs(repo, sha2_full)}

    if args.merge:
        run_cmd(["gh", "pr", "merge", str(pr_number), "--squash"])
    else:
        run_cmd(["gh", "pr", "close", str(pr_number)])
    log_info(f"PR #{pr_number} {'merged' if args.merge else 'closed'}. Waiting for 'PR Preview Down'...")

    wait_for_workflows(
        repo=repo,
        head_sha=sha2_full,
        workflow_names=["PR Preview Down"],
        exclude_run_ids=pre_close_ids,
        timeout_seconds=args.timeout,
        poll_seconds=args.poll,
    )
    log_pass("'PR Preview Down' completed successfully.")

    assert_comment(
        repo=repo,
        pr_number=pr_number,
        expected_status="Destroyed",
        expected_comment_id=comment_id,
    )
    log_pass(
        f"Verified exact same comment (id={comment_id}) flipped to 'Destroyed' with 1 total bot comment."
    )

    # ------------------------------------------------------------------
    # Cleanup local & remote test branch
    # ------------------------------------------------------------------
    log_step("4. Cleaning up test branch")
    run_cmd(["git", "checkout", "main"])
    if args.merge:
        run_cmd(["git", "pull", "--ff-only"])
    run_cmd(["git", "branch", "-D", args.branch], check=False)
    run_cmd(["git", "push", "origin", "--delete", args.branch], check=False)
    log_pass(f"Returned to 'main' and deleted branch '{args.branch}'.")

    print("\nALL BLOCK 3 END-TO-END CHECKS PASSED.", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\n[FAIL] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)