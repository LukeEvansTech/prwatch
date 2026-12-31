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
MAX_PAGES = 10  # the search and check-run APIs stop at 1,000 results
PULL_BODY_MAX = 4000  # characters kept of a pull request's text; the pages read it on every draw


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


def rate_limited(response: net.Response) -> bool:
    """Whether a 403 reports a temporary limit on reads."""
    headers = response.headers
    body = response.body.lower()
    return (
        headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in headers
        or b"rate limit" in body
        or b"abuse detection" in body
    )


class _PageDrift(ValueError):
    """The pages did not account for the advertised number of distinct checks."""


def _pages(path: str, key: str, token: str, *, strict: bool = False, **params: Any) -> list[dict]:
    """Search tolerates repeated hits. A verdict needs a stable count and distinct entries."""
    out: dict[int, dict] = {}
    read = 0
    expected = None
    for page in range(1, MAX_PAGES + 1):
        got = _get(path, token, **params, per_page=PAGE, page=page)
        if got.get("incomplete_results"):
            raise ValueError("GitHub returned an incomplete search")
        total = int(got["total_count"])
        if expected is None:
            expected = total
        read += len(got[key])
        out.update((i["id"], i) for i in got[key])
        if strict and (total != expected or len(out) != read or read > total):
            raise _PageDrift(f"GitHub returned inconsistent pages of {key}")
        if read >= total:
            return list(out.values())
        if not got[key]:
            raise _PageDrift(f"GitHub stopped short: {read} of {total} {key}")
    raise ValueError(f"more {key} than GitHub will list")


def _check_pages(path: str, key: str, token: str, **params: Any) -> list[dict]:
    """A new failure at the front can push a passed check onto the next page. Start over once."""
    try:
        return _pages(path, key, token, strict=True, **params)
    except _PageDrift:
        return _pages(path, key, token, strict=True, **params)


def _account_repo(hit: dict, owner: str) -> str:
    """Search can lag a transfer. Only the destination account may follow the hit."""
    repo = hit["repository_url"].split("/repos/", 1)[1]
    return repo if repo.split("/", 1)[0].lower() == owner.lower() else ""


def open_prs(owner: str, token: str) -> list[dict]:
    """Every open pull request in every repository of one account the token can read."""
    return [
        {
            "repo": repo,
            "number": int(i["number"]),
            "title": i["title"],
            "author": i["user"]["login"],
            "url": i["html_url"],
            "draft": bool(i.get("draft")),
            "created": i["created_at"],
            "updated": i["updated_at"],
        }
        for i in _pages("search/issues", "items", token, q=f"is:pr is:open user:{owner}")
        if (repo := _account_repo(i, owner))
    ]


def _opening(text: str) -> str:
    """The first PULL_BODY_MAX characters of a text at most, ending with a whole line. Only a
    text whose first line is longer than that is cut inside a line."""
    if len(text) <= PULL_BODY_MAX:
        return text
    end = text.rfind("\n", 0, PULL_BODY_MAX + 1)
    return text[: end if end > 0 else PULL_BODY_MAX]


def marked(owner: str, mark: str, token: str) -> list[dict]:
    """What a survey left in one account, newest first: issues labelled ``mark`` and pull
    requests from a branch named ``mark/...``, open or not. Of a pull request's text only the
    opening is kept, for its source links; an issue's is kept whole, because a decision is
    known by a fingerprint of its section."""
    out: list[dict] = []
    for kind, q in (("issue", f'is:issue label:"{mark}"'), ("pr", f"is:pr head:{mark}")):
        for hit in _pages(
            "search/issues", "items", token, q=f"{q} user:{owner}", sort="created", order="desc"
        ):
            i = hit
            if kind == "issue" and hit["state"] == "open":
                # The search index can lag by several revisions. Never bind a
                # number-only completion to the text of an intermediate edit.
                repo = _account_repo(hit, owner)
                if not repo:
                    continue
                i = _get(f"repos/{repo}/issues/{int(hit['number'])}", token)
                if not any(label["name"].lower() == mark.lower() for label in i["labels"]):
                    continue
            body = i.get("body") or ""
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
                    "body": _opening(body) if kind == "pr" else body,
                }
            )
    return out


def repository(repo: str | int, token: str) -> dict:
    """The name and identity GitHub answers for, including after a redirect."""
    data = _get(f"repositories/{repo}" if isinstance(repo, int) else f"repos/{repo}", token)
    return {"repo": data["full_name"], "repo_id": int(data["id"])}


def pull(repo: str, number: int, token: str) -> dict:
    """One pull request: its head, whether it merges cleanly, and how it ended if it has."""
    p = _get(f"repos/{repo}/pulls/{number}", token)
    return {
        "repo": p["base"]["repo"]["full_name"],  # its name now, if the repository was renamed
        "repo_id": int(p["base"]["repo"]["id"]),  # stays the same when the name changes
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
    the failing names). shortcut: every check counts, required or not; the loop's own verdict
    (required rows, soak, plans) is shown beside it when the loop has looked at the pull request.
    """
    try:
        runs = _check_pages(f"repos/{repo}/commits/{sha}/check-runs", "check_runs", token)
    except net.StatusError as e:
        if e.status != 403 or (e.response is not None and rate_limited(e.response)):
            raise
        # Fall back when check runs are forbidden. Workflow runs omit checks posted by
        # other apps, so a temporary limit must leave this read incomplete.
        runs = _check_pages(f"repos/{repo}/actions/runs", "workflow_runs", token, head_sha=sha)
    status = _check_pages(f"repos/{repo}/commits/{sha}/status", "statuses", token)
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
    """(name, tip commit) of each branch whose name starts with ``prefix``. This one list
    GitHub answers whole: it takes no page."""
    got = _get(f"repos/{repo}/git/matching-refs/heads/{quote(prefix)}", token)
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
