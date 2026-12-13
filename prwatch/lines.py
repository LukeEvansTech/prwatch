"""Whose a pull request is, and the words of a row on the phone, written once here."""

from __future__ import annotations

from .config import BOTS, PREFIXES


def whose(pr) -> str:
    mine = pr["author"] in BOTS or (pr["same_repo"] and pr["head_ref"].startswith(PREFIXES))
    return "loop" if mine else "hand-written"


def pull_lines(pr) -> str:
    """A pull request's row on the phone: where and whose, what stands out, the loop's last word."""
    first = f"{pr['repo']}#{pr['number']} · {pr['author']}, "
    first += "the loop's" if whose(pr) == "loop" else "hand-written"
    flags = [
        word
        for word, on in (
            ("Draft", pr["draft"]),
            ("Conflict", pr["mergeable"] == "dirty"),
            (f"Failing: {pr['failing']}", pr["failing"]),
        )
        if on
    ]
    return "\n".join(x for x in (first, " · ".join(flags), pr["last_action"] or "") if x)


def action_lines(a) -> str:
    """One thing the loop did, on the phone: the title, why, the bump and how it ended."""
    bump = a["package"] or ""
    if bump and (a["from_v"] or a["to_v"]):
        bump = f"{bump} {a['from_v']} → {a['to_v']}"
    ended = a["state"] if a["state"] and a["state"] not in ("open", a["action"]) else ""
    lines = (
        a["title"] or "",
        a["why"],
        bump,
        f"Deploy: {a['deploy']}" if a["deploy"] else "",
        f"Since {ended}" if ended else "",
    )
    return "\n".join(x for x in lines if x)
