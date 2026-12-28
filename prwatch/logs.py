"""Reads the loop's records from VictoriaLogs. A failed read raises; it never looks empty."""

from __future__ import annotations

import json

from fieldkit import net

MAX_BYTES = 60_000_000


def query(base: str, logsql: str) -> list[dict]:
    r = net.request(
        "GET", f"{base}/select/logsql/query", params={"query": logsql}, max_bytes=MAX_BYTES
    )
    out = []
    # Only a line feed ends a record. splitlines() also splits at U+2028 and others, which the
    # store writes inside a text as they are. A byte that is not UTF-8 changes its own text only.
    for line in r.body.decode("utf-8", "replace").split("\n"):
        if not line.strip():
            continue
        rec = json.loads(line)
        # The server can break off after answering 200 and leave an error in the body.
        if not isinstance(rec, dict) or "_time" not in rec:
            raise ValueError("the log store answered with something that is not a record")
        out.append(rec)
    return out


def passes(base: str, loop: str, window: str) -> list[dict]:
    return query(base, f'_time:{window} {{app="prwatch",loop="{loop}"}} event:="pass"')


def loop_runs(base: str, loop: str, window: str) -> list[dict]:
    # prsweep is the loop's name before 2026-12-02: its runs are the same history.
    return query(base, f'_time:{window} {{app="loops",loop=~"{loop}|prsweep"}}')
