"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from ipaddress import ip_address

from fieldkit import net
from fieldkit.config import Common, env_str

from . import signed

# PRs by these authors, and PRs on a branch with one of these prefixes in the repository
# itself, are the automated sweep's to work; every other PR is hand-written.
BOTS = ("renovate[bot]", "dependabot[bot]", "github-actions[bot]")
PREFIXES = ("prwatch/", "prsweep/")


@dataclass(frozen=True)
class Settings:
    common: Common
    schedule: str
    owners: tuple[str, ...]
    tokens: dict[str, str] = field(repr=False)  # owner -> read-only GitHub token
    logs_url: str = ""
    loop: str = "prwatch"
    # The keys a pass record may be signed with (signed.py). More than one only while it changes.
    pass_keys: tuple[str, ...] = field(default=(), repr=False)
    refuse_unsigned: bool = False
    lessons_repo: str = ""
    lessons_path: str = ""
    recommend: str = ""  # a survey's issue label and branch prefix; empty: nothing to show
    allowed_hosts: str = ""  # comma separated; with the public URL's host, the only names served
    # The address `serve` listens on. The Dockerfile sets it, so the container is reachable.
    bind_address: str = "127.0.0.1"
    # Opening pull requests for pushed branches (opener.py): off unless all three are set.
    open_token: str = field(default="", repr=False)  # the one write token; never used to read
    open_repos: tuple[str, ...] = ()  # owner/repo
    open_prefixes: tuple[str, ...] = ()  # branch name prefixes

    def token(self, owner: str) -> str:
        return self.tokens.get(owner.lower(), "")  # GitHub account names ignore case


def _token(owner: str) -> str:
    """PRWATCH_GITHUB_TOKEN_<OWNER>. There is no shared default on purpose: GitHub answers a
    search of an account the token cannot see with no results, not an error, so a token lent
    to the wrong account would read as "no open pull requests"."""
    return os.environ.get(
        "PRWATCH_GITHUB_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", owner.upper()), ""
    ).strip()


def _list(name: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in env_str(name).split(",") if x.strip())


def _bind_address() -> str:
    """`PRWATCH_BIND`, by default this machine only. A value that is not an IP address
    stops the app at start-up."""
    raw = env_str("PRWATCH_BIND", "127.0.0.1")
    try:
        ip_address(raw)
    except ValueError:
        raise ValueError(f"PRWATCH_BIND is not an IP address: {raw}") from None
    return raw


def _pass_keys() -> tuple[str, ...]:
    """`PRWATCH_PASS_KEY`: one key, or several with a comma between them. One that is not a key
    stops the app at start-up, and is not repeated in the message."""
    raw = env_str("PRWATCH_PASS_KEY")
    keys = tuple(k.strip() for k in raw.split(",")) if raw else ()
    if not all(signed.KEY.fullmatch(k) for k in keys):
        raise ValueError(
            "PRWATCH_PASS_KEY needs 32 or more letters, digits or _ + / = - in each key"
        )
    return keys


def _refuse_unsigned(keys: tuple[str, ...]) -> bool:
    """`PRWATCH_UNSIGNED_PASSES`, by default `accept`. Another word, or `refuse` with no key to
    check a signature with, stops the app at start-up."""
    raw = env_str("PRWATCH_UNSIGNED_PASSES", "accept")
    if raw not in ("accept", "refuse"):
        raise ValueError(f"PRWATCH_UNSIGNED_PASSES is not accept or refuse: {raw}")
    if raw == "refuse" and not keys:
        raise ValueError("PRWATCH_UNSIGNED_PASSES=refuse needs PRWATCH_PASS_KEY")
    return raw == "refuse"


def load() -> Settings:
    owners = tuple(o.strip() for o in env_str("PRWATCH_OWNERS").split(",") if o.strip())
    lessons = env_str("PRWATCH_LESSONS_REPO")
    # A name that is not owner/repo would put arbitrary text in a request path.
    repos = tuple(
        dict.fromkeys(  # each once, in the order given
            r
            for r in _list("PRWATCH_OPEN_REPOS")
            if re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+", r)
        )
    )
    pass_keys = _pass_keys()
    s = Settings(
        common=Common.load("PRWATCH"),
        schedule=env_str("PRWATCH_SCHEDULE", "*/15 * * * *"),
        owners=owners,
        # The lessons file, or a repository to open pull requests in, may live in an account
        # whose pull requests are not watched.
        tokens={
            o.lower(): _token(o)
            for o in {*owners, lessons.split("/", 1)[0], *(r.split("/")[0] for r in repos)}
            if o
        },
        logs_url=env_str("PRWATCH_LOGS_URL").rstrip("/"),
        loop=env_str("PRWATCH_LOOP", "prwatch"),
        pass_keys=pass_keys,
        refuse_unsigned=_refuse_unsigned(pass_keys),
        lessons_repo=lessons,
        lessons_path=env_str("PRWATCH_LESSONS_PATH", "loops/prwatch/LESSONS.md"),
        recommend=env_str("PRWATCH_RECOMMEND"),
        allowed_hosts=env_str("PRWATCH_ALLOWED_HOSTS"),
        bind_address=_bind_address(),
        open_token=os.environ.get("PRWATCH_OPEN_TOKEN", "").strip(),
        open_repos=repos,
        open_prefixes=_list("PRWATCH_OPEN_PREFIXES"),
    )
    net.set_agent(f"prwatch/{s.common.version} (+https://github.com/LukeEvansTech/prwatch)")
    return s
