"""Timestamps as the stores write them."""

from __future__ import annotations

import datetime as dt
import re


def parse_time(stamp: str) -> dt.datetime | None:
    """An ISO or ledger timestamp in UTC; None when it cannot be read."""
    try:
        # Fractions of a second go first: the log store writes nine digits of them.
        then = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return then if then.tzinfo else then.replace(tzinfo=dt.timezone.utc)
