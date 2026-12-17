"""Reads from the GitHub REST API. Nothing here writes. Every function raises on a failed
read (``net.RequestError`` or ``ValueError``): the caller must never take a failure for an
empty answer."""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import quote

from fieldkit import net

API = "https://api.github.com"
PAGE = 100
MAX_PAGES = 10  # the search API stops at 1,000 results


def _get(path: str, token: str, **params: Any) -> Any:
    r = net.request(
        "GET",
        f"{API}/{path}",
        params=params or None,
        bearer=token,
        redirects=3,  # a renamed repository answers with a redirect on the same host
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    return json.loads(r.body)


def open_prs(owner: str, token: str) -> list[dict]:
    """Every open pull request in every repository of one account the token can read."""
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        got = _get(
            "search/issues", token, q=f"is:pr is:open user:{owner}", per_page=PAGE, page=page
        )
        if got.get("incomplete_results"):
            raise ValueError("GitHub returned an incomplete search")
        for i in got["items"]:
            out.append(
                {
                    "repo": i["repository_url"].split("/repos/", 1)[1],
                    "number": int(i["number"]),
                    "title": i["title"],
                    "author": i["user"]["login"],
                    "url": i["html_url"],
                    "draft": bool(i.get("draft")),
                    "created": i["created_at"],
                    "updated": i["updated_at"],
                }
            )
        if len(out) >= int(got["total_count"]) or not got["items"]:
            return out
    raise ValueError("more open pull requests than one search can list")


def marked(owner: str, mark: str, token: str) -> list[dict]:
    """What a survey left in one account, newest first: issues labelled ``mark`` and pull
    requests from a branch named ``mark/...``, open or not.
    shortcut: the newest 50 of each; page when a survey's history needs to go further back."""
    out: list[dict] = []
    for kind, q in (("issue", f'is:issue label:"{mark}"'), ("pr", f"is:pr head:{mark}")):
        got = _get(
            "search/issues", token, q=f"{q} user:{owner}", per_page=50, sort="created", order="desc"
        )
        if got.get("incomplete_results"):
            raise ValueError("GitHub returned an incomplete search")
        for hit in got["items"]:
            i = hit
            if kind == "issue" and hit["state"] == "open":
                # The search index can lag by several revisions. Never bind a
                # number-only completion to the text of an intermediate edit.
                repo = hit["repository_url"].split("/repos/", 1)[1]
                i = _get(f"repos/{repo}/issues/{int(hit['number'])}", token)
                if not any(label["name"].lower() == mark.lower() for label in i["labels"]):
                    continue
            merged = bool((i.get("pull_request") or {}).get("merged_at"))
            out.append(
                {
                    "kind": kind,
                    "repo": i["repository_url"].split("/repos/", 1)[1],
                    "number": int(i["number"]),
                    "title": i["title"],
                    "url": i["html_url"],
                    "state": "merged" if merged else i["state"],
                    "created": i["created_at"],
                    "updated": i.get("updated_at"),
                    "closed": i.get("closed_at") or "",
                    "body": i.get("body") or "",
                }
            )
    return out


def pull(repo: str, number: int, token: str) -> dict:
    """One pull request: its head, whether it merges cleanly, and how it ended if it has."""
    p = _get(f"repos/{repo}/pulls/{number}", token)
    return {
        "repo": p["base"]["repo"]["full_name"],  # its name now, if the repository was renamed
        "head_ref": p["head"]["ref"],
        "head_sha": p["head"]["sha"],
        "same_repo": bool(p["head"]["repo"])
        and p["head"]["repo"]["full_name"] == p["base"]["repo"]["full_name"],
        "mergeable": p.get("mergeable_state") or "",
        "draft": bool(p.get("draft")),
        "state": "merged" if p.get("merged") else p["state"],
        "closed_at": p.get("closed_at") or "",
        "merged_by": (p.get("merged_by") or {}).get("login", ""),
        "title": p["title"],
    }


# stale: GitHub gave up waiting for the check; it did not pass.
BAD = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "error", "stale"}


def checks(repo: str, sha: str, token: str) -> tuple[str, str]:
    """The state of a commit's check runs and statuses: ('green' | 'red' | 'pending' | 'none',
    the failing names). shortcut: every check counts, required or not, and only the first 100
    of each kind are read; the loop's own verdict (required rows, soak, plans) is shown beside
    it when the loop has looked at the pull request."""
    try:
        runs = _get(f"repos/{repo}/commits/{sha}/check-runs", token, per_page=PAGE)["check_runs"]
    except net.StatusError as e:
        if e.status != 403:
            raise
        # shortcut: a personal token cannot read check runs in a private repository (only a
        # GitHub App can), so read the workflow runs instead; checks other apps post are then
        # not counted. Goes away when the app reads through a GitHub App.
        got = _get(f"repos/{repo}/actions/runs", token, head_sha=sha, per_page=PAGE)
        runs = got["workflow_runs"]
    status = _get(f"repos/{repo}/commits/{sha}/status", token, per_page=PAGE)["statuses"]
    failing = [r["name"] for r in runs if r["conclusion"] in BAD]
    failing += [s["context"] for s in status if s["state"] in BAD]
    waiting = [r for r in runs if r["status"] != "completed"]
    waiting += [s for s in status if s["state"] == "pending"]
    if failing:
        return "red", ", ".join(sorted(set(failing)))
    if waiting:
        return "pending", ""
    return ("green", "") if runs or status else ("none", "")


def text_file(repo: str, path: str, token: str) -> str:
    got = _get(f"repos/{repo}/contents/{path}", token)
    return base64.b64decode(got["content"]).decode("utf-8")


def default_branch(repo: str, token: str) -> str:
    return str(_get(f"repos/{repo}", token)["default_branch"])


def branches(repo: str, prefix: str, token: str) -> list[tuple[str, str]]:
    """(name, tip commit) of each branch whose name starts with ``prefix``.
    shortcut: the first 100; page when one prefix ever holds more."""
    got = _get(f"repos/{repo}/git/matching-refs/heads/{quote(prefix)}", token, per_page=PAGE)
    return [(r["ref"].removeprefix("refs/heads/"), r["object"]["sha"]) for r in got]


def has_pull(repo: str, branch: str, token: str) -> bool:
    """Whether the repository's own branch has ever had a pull request, open or not."""
    head = f"{repo.split('/', 1)[0]}:{branch}"
    return bool(_get(f"repos/{repo}/pulls", token, head=head, state="all", per_page=1))


def ahead(repo: str, base: str, sha: str, token: str) -> bool:
    """Whether a commit holds anything its base branch does not."""
    return int(_get(f"repos/{repo}/compare/{quote(base)}...{sha}", token)["ahead_by"]) > 0


def commit(repo: str, sha: str, token: str) -> tuple[str, str]:
    """A commit's (message, time it was committed)."""
    c = _get(f"repos/{repo}/commits/{sha}", token)["commit"]
    return c["message"], c["committer"]["date"]
