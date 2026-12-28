"""What the survey of upstream repositories left: its decisions, where each came from and how
each ended. Read by the pages and the phone's JSON alike."""

from __future__ import annotations

import functools
import json
import re
import sqlite3
from collections import Counter

from fieldkit import pages
from fieldkit.db import DB, fingerprint

from .repos import repo_ids

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REPLY_KEY = re.compile(r"(rec(?:-\d{1,3})?)\b")
ACTION_REPLY = re.compile(REPLY_KEY.pattern + r"[\s:,.-]*(\S.*)", re.S)
MAX_NUMBER = 9_999_999
PAGE = 100
STATE_TONES = {"merged": "ok", "closed": "warn"}
DECISIONS_TITLE = "Needs your decision"
WAITING_TITLE = "Recommended, waiting to merge"
PROCESSED_TITLE = "Processed"
WHAT = "What it does"
BLOCKS = "What blocks it"
# The Done button's words: a decision settled here leaves the list though its issue stays open.
DONE = "Done"
PUT_BACK = "Put back"
MARKED = "Marked done."
NOT_A_DECISION = "That is not a decision listed now."
DONE_BODY = "Send repo, pr, n, decision_id and the repo_id if shown."
CHANGED = "This decision has changed. Reload it before marking it done or putting it back."
REVIEW = "An earlier Done mark could not be verified. Review this decision."


def is_number(value: object) -> bool:
    """A pull request or issue number as a record carries it: a whole number, never a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_NUMBER


def _plain(text: str) -> str:
    """Markdown from an issue as plain words: link text without its address, no emphasis."""
    text = re.sub(r"\[([^\[\]]{0,300})\]\([^)]{0,300}\)", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", text)).strip()


# A markdown link, then the upstream subject if a dash and backticked words follow it. Here and in
# _plain a link's text holds no bracket and each part has a fixed length, so the time to read a
# text grows with its length only. GitHub's own name limits keep a source under 210 characters.
SOURCE_LINK = re.compile(
    r"\[[^\[\]\n]{0,300}\]\(([^)\s]{0,300})\)(?:\s*[—–-]\s*`([^`\n]{1,200})`)?"
)
UPSTREAM = re.compile(
    r"https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/"
    r"(?:commit/([0-9a-f]{7,40})|pull/([1-9][0-9]{0,6}))"
)


def sources(text: str, own: str = "") -> list[dict]:
    """Where an idea came from: each link in the text to a commit or pull request on GitHub,
    other than in ``own`` (the repository the text lives in). The address is built again from
    the parts read, so nothing else in the text can become a link."""
    out: list[dict] = []
    for m in SOURCE_LINK.finditer(text):
        up = UPSTREAM.fullmatch(m[1])
        if not up or "" in (up[1].strip("."), up[2].strip(".")):  # "." and ".." are no names
            continue
        repo = f"{up[1]}/{up[2]}"
        sha, pr = up[3], up[4]
        url = f"https://github.com/{repo}/" + (f"commit/{sha}" if sha else f"pull/{pr}")
        if repo.lower() == own.lower() or any(s["url"] == url for s in out):
            continue
        out.append(
            {
                "creator": up[1],
                "repo": repo,
                "id": sha[:7] if sha else f"#{pr}",
                "url": url,
                "subject": m[2] or "",
            }
        )
    return out


def _only_sources(para: str) -> bool:
    """A paragraph that says nothing but its source links, their subjects and "and"."""
    rest = SOURCE_LINK.sub(lambda m: "" if UPSTREAM.fullmatch(m[1]) else m[0], para)
    return bool(sources(para)) and not re.sub(r"\band\b|[\s.,;:+—–-]", "", rest)


def decisions(body: str, own: str = "") -> list[dict]:
    """The numbered sections of a survey's issue ("## 1. Title"), one per decision: its number,
    the title and its paragraphs as (label, text), the label being a paragraph's bold opening
    words."""
    parts = re.split(r"^## +(\d{1,3})\. +(.+)$", body, flags=re.M)
    out = []
    for n, title, text in zip(parts[1::3], parts[2::3], parts[3::3]):
        text = re.split(r"^(?:## |---\s*$)", text, maxsplit=1, flags=re.M)[
            0
        ]  # what follows the list
        paras = []
        blocks = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
        # A section opens with where its idea came from.
        found = sources(blocks[0], own) if blocks else []
        if found and _only_sources(blocks[0]):
            blocks = blocks[1:]  # shown as its sources; the words would repeat them
        for para in blocks:
            m = re.match(r"\s*\*\*([^*]+?)\.?\*\*\s*(.*)", para, flags=re.S)
            label, rest = (m.group(1), m.group(2)) if m else ("", para)
            if _plain(rest):
                paras.append((_plain(label), _plain(rest)))
        # Include the original Markdown so a changed link counts even when its label is unchanged.
        section = title.strip() + "\n" + text.strip().replace("\r\n", "\n")
        out.append(
            {
                "n": int(n),
                "decision_id": fingerprint(section),
                "title": _plain(title),
                "paras": paras,
                "sources": found,
            }
        )
    # The loop addresses a section by number only. Duplicate numbers are readable,
    # but disambiguating the link does not make a numbered write safe.
    counts = Counter(d["n"] for d in out)
    for index, d in enumerate(out):
        d["route"] = str(d["n"])
        if counts[d["n"]] > 1:
            d["duplicate"] = True
            d["route"] = f"{d['n']}-{index}-{d['decision_id']}"
    return out


def source_words(src: dict) -> dict:
    """A source as the pages and the phone word it: one line, and its facts."""
    lines = [("By", src["creator"]), ("Repository", src["repo"]), ("Subject", src["subject"])]
    return {
        "text": f"From {src['repo']} {src['id']}",
        "url": src["url"],
        "lines": [{"label": k, "value": v} for k, v in lines if v],
    }


def whole_issue(i: dict) -> dict:
    """An issue with no numbered sections, as its one decision (number 0)."""
    paras = [("", _plain(p)) for p in re.split(r"\n\s*\n", i["body"]) if _plain(p)]
    return {"n": 0, "route": "0", "title": i["title"], "paras": paras, "sources": [], "done": None}


def said(d: dict, label: str) -> str | None:
    """The first paragraph of a decision under a label (WHAT); None if none."""
    return next((t for k, t in d["paras"] if k.lower() == label.lower()), None)


def label_word(label: str) -> str:
    """A paragraph's label as printed in front of it: "What it does."."""
    return f"{label}."


def raised(i: dict, verb: str = "raised") -> str:
    return f"{i['repo']}#{i['number']}, {verb} {pages.ago(i['created'])}"


def delegated_text(when: str | None) -> str | None:
    return f"Delegated {pages.ago(when)}" if when else None


def done_json(i: dict, d: dict) -> dict | None:
    """What the phone sends to mark a decision done; None for an issue with no sections."""
    if not d["n"] or d.get("duplicate"):
        return None
    return {
        "repo": i["repo"],
        **({"repo_id": i["repo_id"]} if i.get("repo_id") else {}),
        "pr": i["number"],
        "n": d["n"],
        "decision_id": d["decision_id"],
        "label": DONE,
    }


def outcome(i: dict) -> tuple[str, str]:
    """How a processed recommendation ended, as (word, tone)."""
    if i["kind"] == "decision":
        return DONE, "ok"
    if i["kind"] == "issue":
        return "Decided", "plain"
    return i["state"].capitalize(), STATE_TONES.get(i["state"], "plain")


def loop_replies(report: dict, time: str) -> dict:
    """The last pass's needs entries keyed rec-<issue>[-<n>], as (why, pass time) by the
    target the Delegate button sends for that recommendation."""
    out = {}
    for n in report.get("needs_you") or []:
        m = re.fullmatch(r"rec-(\d{1,7})(?:-(\d{1,3}))?", str(n.get("key") or ""))
        repo = str(n.get("repo") or "")
        if m and REPO.fullmatch(repo) and n.get("why"):
            key = f"rec-{m[2]}" if m[2] else "rec"
            out[(repo.lower(), int(m[1]), key)] = (str(n["why"]), time)
    return out


def action_replies(db: DB) -> dict:
    """What the loop last said in an action's reason that opens "rec-<n>", as (why, time) by the
    Delegate button's target: a pass can decline a recommendation without raising a need."""
    out = {}
    for r in db.all(
        "SELECT repo, pr, time, why FROM actions WHERE why LIKE 'rec%' ORDER BY time, idx"
    ):
        m = ACTION_REPLY.match(r["why"])
        if m:
            out[(r["repo"].lower(), r["pr"], m[1])] = (m[2], r["time"])
    return out


def rec_target(i: dict, d: dict | None = None) -> dict | None:
    """What the Delegate button sends for a survey's decision: section n of the issue, with its
    decision_id as the revision, or the whole issue ("rec") when it has no numbered sections."""
    if d and (d.get("duplicate") or (not d["n"] and "decision_id" in d)):
        return None
    if d and d["n"]:
        key, revision = f"rec-{d['n']}", d["decision_id"]
    else:
        text = i["title"].strip() + "\n" + i["body"].strip().replace("\r\n", "\n")
        key, revision = "rec", fingerprint(text)
    t = {"repo": i["repo"], "pr": i["number"], "key": key, "revision": revision}
    if i.get("repo_id"):
        t["repo_id"] = i["repo_id"]
    return t


def blocked_targets(repo: str, number: int, sections: list[dict]) -> set[tuple[str, int, str]]:
    """The loop also uses rec-<issue>[-<section>] on reports, sometimes without a PR field."""
    blocked = set()
    if sections:
        for suffix in [""] + [f"-{d['n']}" for d in sections if d.get("duplicate") or not d["n"]]:
            blocked.add((repo.lower(), number, "rec" + suffix))
            report = f"rec-{number}{suffix}"
            blocked.add(("", 0, report))
            if suffix or not any(d["n"] == number for d in sections):
                blocked.add((repo.lower(), number, report))
    return blocked


def cached_issues(c: sqlite3.Connection) -> list[dict]:
    row = c.execute("SELECT value FROM kv WHERE key = 'recommendations'").fetchone()
    if not row:
        return []
    items = json.loads(row["value"]).get("items") or []
    return [i for i in items if i["kind"] == "issue" and i["state"] == "open"]


def withdraw_ambiguous(c: sqlite3.Connection, survey: list[dict] | None = None) -> None:
    """Check existing handovers at upgrade too, before the first successful sweep."""
    if not c.execute("SELECT 1 FROM delegations WHERE key LIKE 'rec%' LIMIT 1").fetchone():
        return
    row = c.execute("SELECT value FROM kv WHERE key = 'renames'").fetchone()
    renames = json.loads(row["value"]) if row else {}
    for i in cached_issues(c) if survey is None else survey:
        if i["kind"] == "issue" and i["state"] == "open":
            repo = renames.get(i["repo"].lower(), i["repo"])
            c.executemany(
                "DELETE FROM delegations WHERE repo = ? AND pr = ? AND key = ?",
                blocked_targets(repo, i["number"], decisions(i["body"], repo)),
            )


def blocked_report_targets(db: DB, renames: dict) -> set[tuple[str, int, str]]:
    blocked: set[tuple[str, int, str]] = set()
    for i in recommendations(db)["waiting"]:
        repo = renames.get(i["repo"].lower(), i["repo"])
        blocked.update(blocked_targets(repo, i["number"], i["decisions"]))
    return blocked


def current_sections(c: sqlite3.Connection, repo: str, number: int, n: int) -> list[dict]:
    """Find all matches in the same survey snapshot as the write."""
    return [
        d
        for i in cached_issues(c)
        if i["repo"].lower() == repo.lower() and i["number"] == number
        for d in decisions(i["body"], i["repo"])
        if n and d["n"] == n
    ]


def mark_done(
    c: sqlite3.Connection, repo: str, number: int, n: int, now: str, decision_id: str
) -> None:
    """Keep the loop's pending completion. It may refer to a replacement section."""
    c.execute(
        "INSERT INTO settled (repo, pr, n, time, decision_id) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(repo, pr, n) DO UPDATE SET time = excluded.time, "
        "decision_id = excluded.decision_id, verified_pass = NULL, verified_revision = NULL",
        (repo, number, n, now, decision_id),
    )


def put_back(
    c: sqlite3.Connection, repo: str, number: int, n: int, now: str, decision_id: str
) -> None:
    """An earlier pass cannot overrule Put back, but it may belong to a replacement."""
    key = (repo, number, n, decision_id)
    c.execute(
        "INSERT OR REPLACE INTO put_backs SELECT repo, pr, n, decision_id, ? FROM settled "
        "WHERE repo = ? AND pr = ? AND n = ? AND decision_id = ?",
        (now, *key),
    )
    c.execute(
        "DELETE FROM settled WHERE repo = ? AND pr = ? AND n = ? AND decision_id = ? "
        "AND pending_time IS NULL",
        key,
    )
    c.execute(
        "UPDATE settled SET decision_id = NULL WHERE repo = ? AND pr = ? AND n = ? AND decision_id = ?",
        key,
    )


def remember(c: sqlite3.Connection, items: list[dict]) -> None:
    """A completion must be newer than both the issue and any Put back of that revision.
    When search still shows an already verified section, leave a later pass pending."""
    withdraw_ambiguous(c, items)
    for i in items:
        if i["kind"] != "issue" or i["state"] != "open" or not i.get("updated"):
            continue
        for d in decisions(i["body"], i["repo"]):
            if d.get("duplicate") or not d["n"]:
                continue
            c.execute(
                "UPDATE settled SET decision_id = ?1, time = COALESCE(pending_time, time), "
                "verified_loop_time = COALESCE(pending_time, time), verified_pass = pending_pass, "
                "verified_revision = ?5, watermark_pass = pending_pass, "
                "pending_time = NULL, pending_pass = NULL "
                "WHERE repo = ?2 AND pr = ?3 AND n = ?4 AND decision_id IS NOT ?1 "
                "AND (pending_time IS NOT NULL OR decision_id IS NULL) "
                "AND julianday(COALESCE(pending_time, time)) > julianday(?5) "
                "AND NOT EXISTS (SELECT 1 FROM put_backs b WHERE b.repo = ?2 AND b.pr = ?3 "
                "AND b.n = ?4 AND b.decision_id = ?1 AND julianday(b.time) >= "
                "julianday(COALESCE(settled.pending_time, settled.time)))",
                (d["decision_id"], i["repo"], i["number"], d["n"], i["updated"]),
            )


@functools.lru_cache(maxsize=2000)
def _read_issue(body: str, repo: str) -> list[dict]:
    """Pages take copies before adding to the decisions of an issue."""
    return decisions(body, repo)


def recommendations(db: DB, configured: bool = True) -> dict:
    """What the survey left: decisions still open, pull requests waiting, and what is done.
    With no survey configured, nothing: what an earlier survey left is no longer read."""
    got = db.get("recommendations", {}) if configured else {}
    items = sorted(got.get("items") or [], key=lambda i: i["created"], reverse=True)
    waiting = [i for i in items if i["kind"] == "issue" and i["state"] == "open"]
    settled = {(r["repo"].lower(), r["pr"], r["n"]): r for r in db.all("SELECT * FROM settled")}
    withdrawn = {
        (r["repo"].lower(), r["pr"], r["n"], r["decision_id"])
        for r in db.all(
            "SELECT b.* FROM put_backs b JOIN settled s USING (repo, pr, n) "
            "WHERE julianday(b.time) >= julianday(COALESCE(s.pending_time, s.time))"
        )
    }
    marked = []
    ids = repo_ids(db) if waiting else {}
    for i in waiting:
        i["repo_id"] = ids.get(i["repo"].lower())
        if "decisions" not in i:  # A survey saved before the first sweep on this version.
            i["decisions"] = [dict(d) for d in _read_issue(i["body"], i["repo"])]
        for d in i["decisions"]:
            d["paras"] = [tuple(p) for p in d["paras"]]  # JSON stores pairs as lists.
            if d.get("duplicate"):
                d["done"] = None
                d["review"] = "This number appears more than once. Check the issue before acting."
                continue
            key = (i["repo"].lower(), i["number"], d["n"])
            row = settled.get(key)
            d["done"] = row["time"] if row and row["decision_id"] == d["decision_id"] else None
            if row and not d["done"] and (*key, d["decision_id"]) not in withdrawn:
                d["review"] = REVIEW
            if d["done"]:
                marked.append(
                    {
                        **i,
                        "kind": "decision",
                        "state": "done",
                        "title": d["title"],
                        "n": d["n"],
                        "closed": d["done"],
                    }
                )
    for i in items:
        if i["kind"] == "pr":
            # Older surveys have no saved links until the next successful sweep.
            i.setdefault("sources", [])
    # An issue whose sections could not be told apart still counts as one decision.
    count = sum(
        len([d for d in i["decisions"] if not d["done"]]) if i["decisions"] else 1 for i in waiting
    )
    read = got.get("read", "")
    if not configured:
        empty = "No survey configured"
    else:
        empty = "Nothing to decide" if read else "Recommendations not read yet"
    return {
        "read": read,
        "waiting": waiting,
        "count": count,
        "count_text": pages.count(count, "decision"),
        "empty_text": empty,
        "open": [i for i in items if i["kind"] == "pr" and i["state"] == "open"],
        "done": sorted(marked, key=lambda i: i["closed"], reverse=True)
        + [i for i in items if i["state"] != "open"],
    }
