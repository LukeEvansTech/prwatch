"""`push-forget` removes one phone, named by the start of its token."""

import pytest
from fieldkit import push
from prwatch import __main__ as cli
from prwatch import config
from prwatch.db import open_db

FIRST, TWIN, OTHER = "ab" * 32, "ab" * 4 + "ef" * 28, "cd" * 32


@pytest.fixture(name="phones")
def fixture_phones(tmp_path, monkeypatch):
    """Three phones, two alike in their first 8 characters; gives the tokens still registered."""
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setattr(cli.logs, "setup", lambda: None)
    db = open_db(config.load().common.db_path)
    for token in (FIRST, TWIN, OTHER):
        push.register(db, token, "production")
    return lambda: {r["token"] for r in db.all("SELECT token FROM fk_devices")}


def test_it_removes_the_one_phone_and_prints_no_token(phones, capsys):
    assert cli.main(["push-forget", OTHER[:8]]) == 0
    assert capsys.readouterr().out == "removed\n"
    assert phones() == {FIRST, TWIN}


@pytest.mark.parametrize(
    "device, why",
    [
        (FIRST[:8], "2 phones start with that"),
        ("ffff", "no phone starts with that"),
        ("", "no device given"),
    ],
)
def test_a_start_that_fits_no_phone_or_two_removes_none(phones, capsys, device, why):
    assert cli.main(["push-forget", device]) == 1
    assert why in capsys.readouterr().out
    assert phones() == {FIRST, TWIN, OTHER}
