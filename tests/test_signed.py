"""The signature a pass record can carry: what is taken, what is not, and in which order."""

import json
import logging
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from prwatch import config, signed, sweep, views
from prwatch.db import open_db
from prwatch.web import create_app

# The fixed example. The program that signs has the same key, record, time and signature in its
# own tests, so neither side can change the rule alone. The key is not a real one.
TEST_KEY = "not-a-real-key-" * 3
OTHER_KEY = "another-made-up-key-" * 2
PASS = (
    '{"actions":[{"repo":"acme/shop","pr":7,"action":"merged","why":"naïve \\"quoted\\"\\nline"}],'
    '"report":{"headline":"One merged"}}'
)
AT = 1767336005  # 2026-01-02T06:40:05Z
SIG = "881b9defb6be1bee" + "10c4327724c53df0" + "28bed1e0f3841d34" + "d0e4b538c4d1f368"
EXAMPLE = {
    "_time": "2026-01-02T06:40:07.123456789Z",
    "app": "prwatch",
    "id": "1767336000-4307",
    "pass": PASS,
    "sig_version": "1",
    "sig_time": str(AT),
    "sig": SIG,
}
NOW = AT + 60


def bare(rec):
    return {k: v for k, v in rec.items() if k not in signed.FIELDS}


def unsigned(run, headline, at=AT, actions=()):
    body = json.dumps({"actions": list(actions), "report": {"headline": headline}})
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
    return {"_time": stamp, "id": run, "pass": body}


def signed_record(run, headline, at=AT, key=TEST_KEY, stored=NOW):
    """A record signed at one time and written by the log store at another."""
    rec = unsigned(run, headline, stored)
    sig = signed.signature(key, run, str(at), rec["pass"])
    return {**rec, "sig_version": "1", "sig_time": str(at), "sig": sig}


@pytest.fixture(name="read")
def fixture_read(tmp_path, monkeypatch):
    """Reads the given records under the given settings, a minute after AT."""
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "acme")
    monkeypatch.setenv("PRWATCH_LOGS_URL", "https://logs.example.test")
    clock = SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic)
    monkeypatch.setattr(sweep, "time", clock)
    monkeypatch.setattr(sweep.logs, "loop_runs", lambda *a: [])

    def read(*records, key=TEST_KEY, unsigned_passes="accept"):
        monkeypatch.setenv("PRWATCH_PASS_KEY", key)
        monkeypatch.setenv("PRWATCH_UNSIGNED_PASSES", unsigned_passes)
        monkeypatch.setattr(sweep.logs, "passes", lambda *a: list(records))
        s = config.load()
        db = open_db(s.common.db_path)
        return db, sweep.read_logs(db, s)

    return read


def headline(db):
    return views.latest_report(db)[0].get("headline")


def counted(db):
    got = db.get("pass_records", {})
    return got["signed"], got["unsigned"], got["refused"]


def test_the_fixed_example_is_taken():
    assert signed.signature(TEST_KEY, EXAMPLE["id"], str(AT), PASS) == SIG
    for refuse in (False, True):
        assert signed.check(EXAMPLE, (TEST_KEY,), refuse, NOW) == "2026-01-02T06:40:05Z"
    # Two keys while the key changes: either one fits.
    for keys in ((OTHER_KEY, TEST_KEY), (TEST_KEY, OTHER_KEY)):
        assert signed.check(EXAMPLE, keys, True, NOW)


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"pass": PASS.replace("One", "Two")}, "wrong signature"),
        ({"pass": PASS + " "}, "wrong signature"),
        ({"pass": PASS.replace("One", "\ud800")}, "wrong signature"),
        ({"id": "1767336000-4308"}, "wrong signature"),
        ({"sig_time": str(AT + 1)}, "wrong signature"),
        ({"sig": SIG[::-1]}, "wrong signature"),
        ({"sig_version": "2"}, "unknown signature version"),
        ({"sig_version": 1}, "unknown signature version"),
        ({"sig_version": ""}, "unknown signature version"),
        ({"sig": ""}, "incomplete signature"),
        ({"sig": SIG.upper()}, "incomplete signature"),
        ({"sig": "é" * 64}, "incomplete signature"),
        ({"sig_time": ""}, "incomplete signature"),
        ({"sig_time": AT}, "incomplete signature"),
        ({"sig_time": f"{AT}\n"}, "incomplete signature"),
        ({"id": None}, "incomplete signature"),
        ({"id": "1767336000\n4307"}, "incomplete signature"),
        ({"pass": None}, "incomplete signature"),
    ],
)
def test_a_signature_that_does_not_fit_is_refused_in_both_modes(change, reason):
    for refuse in (False, True):
        with pytest.raises(signed.Refused, match=f"^{reason}$"):
            signed.check({**EXAMPLE, **change}, (TEST_KEY,), refuse, NOW)


def test_another_key_does_not_fit():
    with pytest.raises(signed.Refused, match="^wrong signature$"):
        signed.check(EXAMPLE, (OTHER_KEY,), False, NOW)


def test_the_window_on_each_side():
    assert signed.MAX_AGE_S == sweep.RETENTION_DAYS * 86400  # a first read takes all it finds
    oldest, newest = AT + signed.MAX_AGE_S + signed.SKEW_S, AT - signed.SKEW_S
    for refuse in (False, True):
        assert signed.check(EXAMPLE, (TEST_KEY,), refuse, oldest)
        assert signed.check(EXAMPLE, (TEST_KEY,), refuse, newest)
        with pytest.raises(signed.Refused, match="^signed too long ago$"):
            signed.check(EXAMPLE, (TEST_KEY,), refuse, oldest + 1)
        with pytest.raises(signed.Refused, match="^signed in the future$"):
            signed.check(EXAMPLE, (TEST_KEY,), refuse, newest - 1)


def test_a_record_without_a_signature_follows_the_setting():
    assert signed.check(bare(EXAMPLE), (TEST_KEY,), False, NOW) == ""
    with pytest.raises(signed.Refused, match="^not signed$"):
        signed.check(bare(EXAMPLE), (TEST_KEY,), True, NOW)
    # Without a key nothing can be checked, so a signed record is read like any other.
    assert signed.check(EXAMPLE, (), False, NOW) == ""
    for rec in (EXAMPLE, bare(EXAMPLE)):
        with pytest.raises(signed.Refused, match="^no key to check it with$"):
            signed.check(rec, (), True, NOW)


def test_refused_records_are_counted_and_the_rest_are_read(read, caplog):
    good = signed_record("run-1", "Signed")
    plain = unsigned("run-2", "Plain", AT - 60)
    wrong = {**signed_record("run-3", "Changed"), "sig": SIG}
    with caplog.at_level(logging.WARNING):
        db, got = read(plain, wrong, good)
    assert got == (2, True)  # two stored, and read in part
    assert counted(db) == (1, 1, 1) and headline(db) == "Signed"
    assert "{'wrong signature': 1}" in caplog.text and TEST_KEY not in caplog.text
    db, got = read(plain, wrong, good, unsigned_passes="refuse")
    assert got == (1, True) and counted(db) == (1, 0, 2)
    db, got = read(good, unsigned_passes="refuse")
    assert got == (1, False) and counted(db) == (1, 0, 0)


def test_passes_are_dated_by_the_signed_time(read):
    # The log store took them in the other order.
    newer = signed_record("run-2", "Newer", AT, stored=NOW - 50)
    older = signed_record("run-1", "Older", AT - 900, stored=NOW)
    db, _ = read(newer, older)
    assert headline(db) == "Newer"
    rows = db.all("SELECT id, time, signed_at FROM passes ORDER BY time")
    assert [r["id"] for r in rows] == ["run-1", "run-2"]
    assert all(r["time"] == r["signed_at"] for r in rows)


@pytest.mark.parametrize("mode", ["accept", "refuse"])
def test_an_older_record_that_arrives_again_does_not_become_the_newest(read, mode):
    older = signed_record("run-1", "Older", AT - 900, stored=AT - 899)
    newer = signed_record("run-2", "Newer", AT)
    db, _ = read(older, newer, unsigned_passes=mode)
    before = [tuple(r) for r in db.all("SELECT * FROM passes ORDER BY id")]
    again = {**older, "_time": unsigned("x", "", NOW)["_time"]}
    db, got = read(newer, again, unsigned_passes=mode)
    assert got == (2, False) and headline(db) == "Newer"
    assert [tuple(r) for r in db.all("SELECT * FROM passes ORDER BY id")] == before


def test_of_two_records_with_one_id_the_one_signed_last_stays(read):
    act = {"repo": "acme/shop", "pr": 7, "action": "merged", "why": "ok"}
    first = signed_record("run-1", "First", AT - 30)
    last = signed_record("run-1", "Last", AT)
    plain = unsigned("run-1", "Plain", NOW, [act])
    for records in ((first, last, plain), (plain, last, first), (last,), (first,), (plain,)):
        db, got = read(*records)
        assert got == (len(records), False) and headline(db) == "Last"
        assert not db.all("SELECT 1 FROM actions")


def test_a_pass_read_before_the_key_was_set_is_checked_when_it_is(read):
    rec = signed_record("run-1", "Signed", AT, stored=NOW)
    db, got = read(rec, key="")
    assert got == (1, False) and counted(db) == (0, 1, 0)
    assert tuple(db.one("SELECT time, signed_at FROM passes")) == (rec["_time"], "")
    db, _ = read(rec)
    assert tuple(db.one("SELECT time, signed_at FROM passes")) == ("2026-01-02T06:40:05Z",) * 2


def test_a_record_is_read_whole_whatever_its_text_holds(monkeypatch):
    rec = signed_record("run-1", "One\u2028two\u0085three")
    rec["pass"] = json.dumps(json.loads(rec["pass"]), ensure_ascii=False)
    rec["sig"] = signed.signature(TEST_KEY, "run-1", str(AT), rec["pass"])
    lines = [json.dumps(rec, ensure_ascii=False).encode(), b'{"_time":"x","pass":"\xff"}', b""]
    answer = SimpleNamespace(body=b"\n".join(lines))
    monkeypatch.setattr(sweep.logs.net, "request", lambda *a, **k: answer)
    got = sweep.logs.passes("https://logs.example.test", "prwatch", "2d")
    assert got[0] == rec and len(got) == 2
    assert signed.check(got[0], (TEST_KEY,), True, NOW)
    answer.body += b"cannot read"  # an error after the records is still a failed read
    with pytest.raises(ValueError):
        sweep.logs.passes("https://logs.example.test", "prwatch", "2d")


def test_settings_that_cannot_work_stop_the_app(monkeypatch):
    assert not config.load().pass_keys and not config.load().refuse_unsigned
    monkeypatch.setenv("PRWATCH_UNSIGNED_PASSES", "refuse")
    with pytest.raises(ValueError, match="needs PRWATCH_PASS_KEY"):
        config.load()
    monkeypatch.setenv("PRWATCH_PASS_KEY", f" {TEST_KEY}, {OTHER_KEY}\n")
    s = config.load()
    assert s.pass_keys == (TEST_KEY, OTHER_KEY) and s.refuse_unsigned
    assert TEST_KEY not in repr(s)
    for word in ("refused", "true", "no"):
        monkeypatch.setenv("PRWATCH_UNSIGNED_PASSES", word)
        with pytest.raises(ValueError, match="not accept or refuse"):
            config.load()
    monkeypatch.setenv("PRWATCH_UNSIGNED_PASSES", "accept")
    for bad in ("short", f"{TEST_KEY},", ",", f"{TEST_KEY},short", TEST_KEY + "é"):
        monkeypatch.setenv("PRWATCH_PASS_KEY", bad)
        with pytest.raises(ValueError, match="^PRWATCH_PASS_KEY needs [^:]*in each key$"):
            config.load()


def test_the_metrics_count_the_records_while_there_is_a_key(read):
    rec = signed_record("run-1", "Signed")
    db, _ = read(rec, key="")
    got = TestClient(create_app(config.load(), db)).get("/metrics").text
    assert "prwatch_pass_records" not in got
    db, _ = read(rec, unsigned("run-2", "Plain"))
    got = TestClient(create_app(config.load(), db)).get("/metrics").text
    for result, n in (("signed", 1), ("unsigned", 1), ("refused", 0)):
        assert f'prwatch_pass_records{{result="{result}"}} {n}\n' in got
