"""Repository names in current reads and in passes published before a name was reused."""

from __future__ import annotations

import re

from fieldkit.db import DB

GITHUB = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/|$)")


def pass_names(db: DB, generation: int) -> dict[str, str]:
    """The first reuse after this pass was read tells us which repository it meant."""
    names = db.get("renames", {})
    for row in db.all(
        "SELECT name, repo FROM reused_names WHERE generation > ? ORDER BY generation DESC",
        generation,
    ):
        names[row["name"].lower()] = row["repo"]
    return names


def repo_ids(db: DB) -> dict[str, int]:
    """Only names with one known GitHub identity."""
    return {
        r["repo"].lower(): r["repo_id"]
        for r in db.all(
            "SELECT repo, MIN(repo_id) repo_id FROM prs WHERE repo_id IS NOT NULL "
            "GROUP BY repo HAVING MIN(repo_id) = MAX(repo_id)"
        )
    }


def resolve(item: dict, names: dict[str, str]) -> None:
    """Keep a repository and its GitHub link together. Never rewrite free text."""
    repo = str(item.get("repo") or "")
    if repo.lower() in names:
        item["repo"] = names[repo.lower()]
    url = str(item.get("url") or "")
    link = GITHUB.match(url)
    if link and link[1].lower() in names:
        item["url"] = f"https://github.com/{names[link[1].lower()]}" + url[link.end(1) :]


def mentions(item: dict, names: set[str]) -> bool:
    """A report may identify a repository by its link alone."""
    link = GITHUB.match(str(item.get("url") or ""))
    return str(item.get("repo") or "").lower() in names or bool(link and link[1].lower() in names)
