"""Create or update the eval gate's pull request comment.

Run by the eval-gate action. One comment per marker: the comment holding the
hidden marker is updated in place, otherwise a new one is created. Uses only
the standard library, through the GitHub REST API and the job's token.

Environment: GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_API_URL (optional),
PR_NUMBER, SUMMARY_PATH, COMMENT_MARKER.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

DEFAULT_MARKER = "<!-- fi-eval-gate -->"
MAX_PAGES = 50

Request = Callable[[str, str, dict[str, Any] | None], tuple[int, Any]]


def github_request(token: str) -> Request:
    def request(method: str, url: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as response:  # nosec B310 - https API URL
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else None

    return request


def comment_body(summary: str, marker: str) -> str:
    return f"{marker}\n{summary.rstrip()}\n"


def find_comment(request: Request, api: str, repo: str, number: int, marker: str) -> int | None:
    for page in range(1, MAX_PAGES + 1):
        _, comments = request(
            "GET", f"{api}/repos/{repo}/issues/{number}/comments?per_page=100&page={page}", None
        )
        if not comments:
            return None
        for comment in comments:
            # Only a bot's comment (the job token's) is ours to edit; a person may quote the marker.
            author = comment.get("user") or {}
            if author.get("type") == "Bot" and marker in (comment.get("body") or ""):
                return int(comment["id"])
        if len(comments) < 100:
            return None
    return None


def upsert_comment(
    request: Request, api: str, repo: str, number: int, summary: str, marker: str = DEFAULT_MARKER
) -> str:
    """Update the marked comment, or create it. Returns "updated" or "created"."""
    body = comment_body(summary, marker)
    existing = find_comment(request, api, repo, number, marker)
    if existing is not None:
        request("PATCH", f"{api}/repos/{repo}/issues/comments/{existing}", {"body": body})
        return "updated"
    request("POST", f"{api}/repos/{repo}/issues/{number}/comments", {"body": body})
    return "created"


def main(argv: list[str] | None = None) -> int:
    env = os.environ
    token = env.get("GITHUB_TOKEN", "")
    repo = env.get("GITHUB_REPOSITORY", "")
    number = env.get("PR_NUMBER", "")
    summary_path = env.get("SUMMARY_PATH", "")
    marker = env.get("COMMENT_MARKER") or DEFAULT_MARKER
    api = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    if not (token and repo and number.isdigit() and summary_path):
        print("eval-gate: not commenting (no token, repository, pull request or summary).", file=sys.stderr)
        return 0
    try:
        with open(summary_path, encoding="utf-8") as handle:
            summary = handle.read()
    except OSError as exc:
        print(f"eval-gate: no summary to comment ({exc}).", file=sys.stderr)
        return 0
    try:
        action = upsert_comment(github_request(token), api, repo, int(number), summary, marker)
    except urllib.error.HTTPError as exc:
        hint = (
            " The workflow needs `permissions: pull-requests: write`; on a pull request from a fork"
            " the token is read-only and cannot comment."
            if exc.code in (403, 404)
            else ""
        )
        print(f"::warning::eval-gate could not comment on the pull request (HTTP {exc.code}).{hint}")
        return 0
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"::warning::eval-gate could not comment on the pull request ({exc}).")
        return 0
    print(f"eval-gate: {action} the pull request comment.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
