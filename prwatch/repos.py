"""Repository names in current reads and in passes published before a name was reused."""

from __future__ import annotations

import json
import re

from fieldkit.db import DB

UNAVAILABLE = "@unavailable/"  # cannot be a GitHub owner
MIXED = UNAVAILABLE + "mixed/"  # old records without an identifiable owner
DELEGATION_DAYS = 7  # a delegation not acted on in this time has to be made again
GITHUB = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/|$)")

# A link to a pull request or an issue, or to a page under it such as its checks.
LINK = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d{1,7})"
    r"(?:/[A-Za-z0-9/_-]*)?(?:[#?].*)?"
)


def repo_label(value: object) -> str:
    """An unavailable address is an internal key, not a repository name."""
    name = str(value or "")
    return "Unavailable repository" if name.startswith(UNAVAILABLE) else name


def pass_names(db: DB, generation: int, unwatched: str) -> dict[str, str]:
    """The first reuse after this pass was read tells us which repository it meant."""
    names = db.get("renames", {})
    for row in db.all(
        "SELECT name, repo FROM reused_names WHERE generation > ? ORDER BY generation DESC",
        generation,
    ):
        names[row["name"].lower()] = row["repo"]
    # An inaccessible name may have been reused. Work first seen in that gap
    # stays detached even after restoring access to the original repository.
    names.update((name, UNAVAILABLE + name) for name in json.loads(unwatched))
    return names


def repo_ids(db: DB) -> dict[str, int]:
    """Use direct reads first. On upgrade only unambiguous pull histories identify a name."""
    return repo_history(db)[0]


def repo_history(db: DB) -> tuple[dict[str, int], set[str]]:
    """Separate known owners from names shared by multiple legacy pull histories."""
    known = {r["repo"].lower(): r["repo_id"] for r in db.all("SELECT * FROM repositories")}
    mixed = set()
    for row in db.all(
        "SELECT repo, MIN(repo_id), MAX(repo_id) FROM prs WHERE repo_id IS NOT NULL GROUP BY repo"
    ):
        name = row["repo"].lower()
        if name not in known:
            if row[1] == row[2]:
                known[name] = row[1]
            else:
                mixed.add(name)
    return known, mixed


def matches_owner(db: DB, name: str, repo_id: int | None) -> bool:
    """A legacy button may outlive the original pull, even at an identical revision."""
    repo = db.get("renames", {}).get(name.lower(), name)
    if repo.startswith(UNAVAILABLE):
        return False
    if db.one("SELECT 1 FROM unresolved_names WHERE repo IN (?, ?)", name, repo):
        return False
    if repo_id is not None:
        return repo_ids(db).get(repo.lower()) == repo_id
    return not db.one(
        "SELECT 1 FROM reused_names WHERE name IN (?1, ?2) "
        "UNION ALL SELECT 1 FROM repositories WHERE repo IN (?1, ?2) AND reused "
        "UNION ALL SELECT 1 FROM prs WHERE repo = ?2 GROUP BY repo HAVING MIN(repo_id) != MAX(repo_id) LIMIT 1",
        name,
        repo,
    )


def resolve(item: dict, names: dict[str, str]) -> None:
    """Keep a repository and its GitHub link together. Never rewrite free text."""
    repo = str(item.get("repo") or "")
    if repo.lower() in names:
        item["repo"] = names[repo.lower()]
    url = str(item.get("url") or "")
    link = GITHUB.match(url)
    if link and link[1].lower() in names:
        target = names[link[1].lower()]
        item["url"] = (
            ""
            if target.startswith(UNAVAILABLE)
            else f"https://github.com/{target}" + url[link.end(1) :]
        )
        if target.startswith(UNAVAILABLE):
            item["_blocked"] = True
    if str(item.get("repo") or "").startswith(UNAVAILABLE):
        item["_blocked"] = True


def named_repos(item: dict) -> set[str]:
    """A report may identify a repository by its link alone."""
    names = {str(item["repo"]).lower()} if item.get("repo") else set()
    if link := GITHUB.match(str(item.get("url") or "")):
        names.add(link[1].lower())
    return names
