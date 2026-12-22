"""The Lessons page: the file the loop writes, and the packages that needed more than a merge."""

from __future__ import annotations

import re

from fieldkit import markdown
from fieldkit.db import DB
from fieldkit.find import matches

HEAD = re.compile(r"\s*(#{1,6}) ")
MARK = re.compile(r"\s*(#{1,6}|[-*+]|\d+[.)]) ")  # a line that is a block of its own
# Actions that mean a bump did not simply go through.
TROUBLE = ("fixed", "reran", "handed-over", "closed", "rolled-back")


def lesson_blocks(text: str) -> list[tuple[str, str]]:
    """The lessons file as (kind, text) pairs: h1, h2, li or p. Enough for a file the loop
    writes in one plain shape; anything else is shown as a paragraph."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("## "):
            out.append(("h2", line[3:]))
        elif line.startswith("# "):
            out.append(("h1", line[2:]))
        elif line.startswith(("- ", "* ")):
            out.append(("li", line[2:]))
        elif line:
            out.append(("p", line))
    return out


def lessons_matching(q: str, text: str) -> str:
    """The lessons file cut to the bullets and paragraphs a search matches, each under its
    headings. A heading's own words find everything under it."""
    if not q.strip():
        return text
    parts: list[str] = []
    blank = True
    for line in text.splitlines():
        # an indented line goes on with its bullet, and a paragraph with the line above it
        if not parts or MARK.match(line) or HEAD.match(parts[-1]):
            goes_on = False
        else:
            goes_on = line[:1].isspace() or not (blank or MARK.match(parts[-1]))
        blank = not line.strip()
        if goes_on:
            parts[-1] += "\n" + line
        elif not blank:
            parts.append(line)
    out, last = "", -1
    heads: list[tuple[int, str]] = []  # the headings above, and those of them not yet shown
    due: list[tuple[int, str]] = []
    for n, part in enumerate(parts):
        if head := HEAD.match(part):
            level = len(head[1])
            # the file's own title is on no page
            here = [(level, part)] if level > 1 else []
            heads = [h for h in heads if h[0] < level] + here
            due = [h for h in due if h[0] < level] + here
        elif matches(q, *(h for _, h in heads), part):
            out += "".join(f"\n\n{h}" for _, h in due)
            # one list only for neighbours, or the numbers of a numbered one would close up
            near = not due and last == n - 1 and MARK.match(part) and MARK.match(parts[last])
            out += ("\n" if near else "\n\n") + part.rstrip()
            due, last = [], n
    return out.strip("\n")


def lesson_content(text: str) -> list[dict]:
    """The lessons file in the phone's shared block shape. The file's own title is left out:
    the screen already carries it."""
    return [b for b in markdown.plain(markdown.blocks(text)) if b.get("level") != 1]


def biting(db: DB, q: str = "") -> list:
    """Packages the loop had to do more than merge for, searched before the list is cut."""
    marks = ", ".join("?" * len(TROUBLE))
    return db.all(
        "SELECT package, COUNT(*) AS bumps,"  # nosec B608
        f" SUM(action IN ({marks})) AS trouble FROM actions WHERE package != ''"
        " AND found(?, package)"
        " GROUP BY package HAVING trouble > 0 ORDER BY trouble DESC, bumps DESC LIMIT 30",
        *TROUBLE,
        q,
    )
