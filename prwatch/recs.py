"""What the survey of upstream repositories left: its decisions, where each came from and how
each ended. Read by the pages and the phone's JSON alike."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter

from fieldkit import pages
from fieldkit.db import DB, fingerprint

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
DONE_BODY = "Send repo, pr, n and decision_id."
CHANGED = "This decision has changed. Reload it before marking it done or putting it back."
REVIEW = "An earlier Done mark could not be verified. Review this decision."


def _plain(text: str) -> str:
    """Markdown from an issue as plain words: link text without its address, no emphasis."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", text)).strip()


# A markdown link, then the upstream subject if a dash and backticked words follow it.
SOURCE_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]*)\)(?:\s*[—–-]\s*`([^`\n]{1,200})`)?")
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


def rec_target(i: dict, d: dict | None = None) -> dict | None:
    """What the Delegate button sends for a survey's decision: section n of the issue, or the
    whole issue ("rec") when it has no numbered sections."""
    if d and d.get("duplicate"):
        return None
    return {"repo": i["repo"], "pr": i["number"], "key": f"rec-{d['n']}" if d and d["n"] else "rec"}


def blocked_keys(sections: list[dict]) -> set[str]:
    """A whole issue can be handed over only while it has no numbered sections."""
    if not sections:
        return set()
    return {"rec"} | {f"rec-{d['n']}" for d in sections if d.get("duplicate")}


def current_sections(c: sqlite3.Connection, repo: str, number: int, n: int) -> list[dict]:
    """Find all matches in the same survey snapshot as the write."""
    row = c.execute("SELECT value FROM kv WHERE key = 'recommendations'").fetchone()
    items = json.loads(row["value"])["items"] if row else []
    return [
        d
        for i in items
        if i["kind"] == "issue"
        and i["state"] == "open"
        and i["repo"].lower() == repo.lower()
        and i["number"] == number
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
        "decision_id = excluded.decision_id, put_back_id = NULL",
        (repo, number, n, now, decision_id),
    )


def put_back(c: sqlite3.Connection, repo: str, number: int, n: int, decision_id: str) -> None:
    """Withdraw this mark without losing a pending completion for a replacement."""
    key = (repo, number, n, decision_id)
    c.execute(
        "DELETE FROM settled WHERE repo = ? AND pr = ? AND n = ? AND decision_id = ? "
        "AND pending_time IS NULL",
        key,
    )
    c.execute(
        "UPDATE settled SET put_back_id = decision_id, decision_id = NULL "
        "WHERE repo = ? AND pr = ? AND n = ? AND decision_id = ?",
        key,
    )


def remember(c: sqlite3.Connection, items: list[dict]) -> None:
    """Bind a number-only legacy or loop mark only when GitHub dates the issue's last
    update strictly before the mark. A later edit or an unknown date needs review."""
    for i in items:
        if i["kind"] != "issue" or i["state"] != "open":
            continue
        sections = decisions(i["body"], i["repo"])
        # Stop offering an earlier delegation to the loop once its key is ambiguous.
        c.executemany(
            "DELETE FROM delegations WHERE repo = ? AND pr = ? AND key = ?",
            [(i["repo"], i["number"], key) for key in blocked_keys(sections)],
        )
        for d in sections:
            if d.get("duplicate") or not i.get("updated"):
                continue
            # A Put back during an outage cancels that pass only for the section
            # the user saw. A replacement can still claim its own completion.
            c.execute(
                "DELETE FROM settled WHERE repo = ? AND pr = ? AND n = ? AND put_back_id = ?",
                (i["repo"], i["number"], d["n"], d["decision_id"]),
            )
            c.execute(
                "UPDATE settled SET decision_id = ?, "
                "time = CASE WHEN decision_id = ?1 THEN time ELSE COALESCE(pending_time, time) END, "
                "pending_time = NULL, put_back_id = NULL WHERE repo = ? AND pr = ? AND n = ? "
                "AND (decision_id IS NULL OR pending_time IS NOT NULL) "
                "AND julianday(COALESCE(pending_time, time)) > julianday(?)",
                (d["decision_id"], i["repo"], i["number"], d["n"], i["updated"]),
            )


def recommendations(db: DB, configured: bool = True) -> dict:
    """What the survey left: decisions still open, pull requests waiting, and what is done.
    With no survey configured, nothing: what an earlier survey left is no longer read."""
    got = db.get("recommendations", {}) if configured else {}
    items = sorted(got.get("items") or [], key=lambda i: i["created"], reverse=True)
    waiting = [i for i in items if i["kind"] == "issue" and i["state"] == "open"]
    settled = {(r["repo"].lower(), r["pr"], r["n"]): r for r in db.all("SELECT * FROM settled")}
    marked = []
    for i in waiting:
        i["decisions"] = decisions(i["body"], i["repo"])
        for d in i["decisions"]:
            if d.get("duplicate"):
                d["done"] = None
                d["review"] = "This number appears more than once. Check the issue before acting."
                continue
            row = settled.get((i["repo"].lower(), i["number"], d["n"]))
            d["done"] = row["time"] if row and row["decision_id"] == d["decision_id"] else None
            if row and not d["done"] and row["put_back_id"] != d["decision_id"]:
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
            # None until a sweep has kept the pull request's body.
            i["sources"] = sources(i.get("body") or "", i["repo"])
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
        "done": (
            sorted(marked, key=lambda i: i["closed"], reverse=True)
            + [i for i in items if i["state"] != "open"]
        )[:PAGE],
    }
