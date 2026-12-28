"""The signature a pass record can carry, and when a record is taken.

A signed record has three more fields, all text: ``sig_version`` ("1"), ``sig_time`` (when it was
signed, in whole seconds since 1970, ten digits) and ``sig`` (HMAC-SHA256, 64 lowercase
hexadecimal characters). What is signed, byte for byte, in UTF-8:

    prwatch/pass/1 LF <id> LF <sig_time> LF <pass>      (LF is one 0x0A byte; none after <pass>)

``<pass>`` is the text of the record's ``pass`` field, which is a JSON string that holds JSON. The
string itself is signed and checked, before it is parsed, so how a program writes JSON cannot
matter. The first three parts cannot hold a line feed, so two different records never give the
same bytes. ``prwatch`` is the ``app`` label the record is read by. The key is used as it stands,
as text. The program that signs has the same rule: a change here is a new version there too.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re

VERSION = "1"
FIELDS = ("sig_version", "sig_time", "sig")
KEY = re.compile(r"[A-Za-z0-9_+/=-]{32,}")
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_TIME = re.compile(r"[1-9][0-9]{9}")
_SIG = re.compile(r"[0-9a-f]{64}")
# The oldest record the app ever asks the log store for (sweep.RETENTION_DAYS), so a first read
# takes everything it finds there. SKEW is how far the two clocks may be apart.
MAX_AGE_S, SKEW_S = 28 * 86400, 600


class Refused(ValueError):
    """Why a record is not taken. The text is fixed, so it can be logged and counted."""


def signature(key: str, pass_id: str, at: str, payload: str) -> str:
    text = f"prwatch/pass/{VERSION}\n{pass_id}\n{at}\n{payload}"
    # A lone surrogate, which JSON can spell, has no UTF-8 form: it must not stop the read.
    return hmac.new(key.encode(), text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def check(rec: dict, keys: tuple[str, ...], refuse_unsigned: bool, now: float) -> str:
    """The time a record was signed, as the log store writes one; empty for a record taken
    without a signature. Raises ``Refused`` for one that is not taken.

    Without a key no signature can be checked. Such a record counts as unsigned, so that records
    can be signed before the app has the key."""
    if not keys:
        if refuse_unsigned:
            raise Refused("no key to check it with")
        return ""
    if not any(rec.get(f) for f in FIELDS):
        if refuse_unsigned:
            raise Refused("not signed")
        return ""
    version, at, sig, pass_id, payload = (rec.get(f) for f in (*FIELDS, "id", "pass"))
    if version != VERSION:
        raise Refused("unknown signature version")
    if (
        not (isinstance(at, str) and _TIME.fullmatch(at))
        or not (isinstance(sig, str) and _SIG.fullmatch(sig))
        or not (isinstance(pass_id, str) and _ID.fullmatch(pass_id))
        or not isinstance(payload, str)
    ):
        raise Refused("incomplete signature")
    # Every key is tried, so the time taken does not say which one fitted.
    fits = [hmac.compare_digest(signature(k, pass_id, at, payload), sig) for k in keys]
    if not any(fits):
        raise Refused("wrong signature")
    age = now - int(at)
    if age > MAX_AGE_S + SKEW_S:
        raise Refused("signed too long ago")
    if age < -SKEW_S:
        raise Refused("signed in the future")
    return dt.datetime.fromtimestamp(int(at), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
