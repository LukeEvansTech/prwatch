"""Who may reach the pages: known host names only, and a write only from our own pages or a
client that sends no browser headers (curl). Every name here is made up."""

import json
import logging
import os
import time

import pytest
from fastapi.testclient import TestClient
from prwatch import config, sweep, views
from prwatch.db import open_db
from prwatch.web import create_app

HOST = "prwatch.example.test"
OURS = f"https://{HOST}"
CROSS = [
    {"origin": "https://elsewhere.example"},
    {"sec-fetch-site": "cross-site"},
    {"origin": "null"},
]
# One of each kind of write: the Delegate form and the "Run now" button.
WRITES = [
    ("/delegate", {"data": {"repo": "", "pr": "0", "key": "shop-plan", "back": "/"}}),
    ("/runs/now", {}),
]


def build(tmp_path, monkeypatch, **env):
    """The app with only the given settings: nothing inherited from the shell running the tests."""
    for name in list(os.environ):
        if name.startswith("PRWATCH_") or name in ("APP_VERSION", "APPRISE_URLS"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    s = config.load()
    db = open_db(s.common.db_path)
    started: list[str] = []
    monkeypatch.setattr(sweep, "run", lambda *a: started.append(a[2]) or 0)
    return create_app(s, db), db, started


def delegated(db):
    return db.one("SELECT COUNT(*) n FROM delegations")["n"]


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    return build(
        tmp_path, monkeypatch, PRWATCH_PUBLIC_URL=OURS, PRWATCH_ALLOWED_HOSTS="prwatch.internal"
    )


def test_an_unknown_host_is_refused_once_hosts_are_configured(guarded):
    app, _, _ = guarded
    assert TestClient(app, base_url="http://elsewhere.example").get("/").status_code == 400
    assert TestClient(app, base_url=OURS).get("/").status_code == 200
    assert TestClient(app, base_url="http://prwatch.internal:8080").get("/").status_code == 200
    assert TestClient(app, base_url="http://localhost:8080").get("/").status_code == 200


def test_probes_and_the_scrape_answer_under_any_host(guarded):
    client = TestClient(guarded[0], base_url="http://10.0.0.9:8080")
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/prs").status_code == 400


def test_the_loop_reads_delegations_under_the_public_name_with_no_browser_headers(guarded):
    assert TestClient(guarded[0], base_url=OURS).get("/delegations").status_code == 200


def test_with_no_hosts_configured_any_host_is_answered_and_a_warning_says_so(
    tmp_path, monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING):
        app, _, _ = build(tmp_path, monkeypatch)
    assert "PRWATCH_ALLOWED_HOSTS" in caplog.text
    assert TestClient(app, base_url="http://anything.example").get("/").status_code == 200


@pytest.mark.parametrize("headers", CROSS)
@pytest.mark.parametrize("path,kw", WRITES)
def test_a_write_another_site_sent_is_refused_and_changes_nothing(guarded, path, kw, headers):
    app, db, started = guarded
    client = TestClient(app, base_url=OURS)
    got = client.post(path, headers=headers, follow_redirects=False, **kw)
    assert got.status_code == 403
    time.sleep(0.05)  # a sweep wrongly started would be on its own thread
    assert delegated(db) == 0 and started == []


@pytest.mark.parametrize(
    "headers", [{"origin": OURS, "sec-fetch-site": "same-origin"}, {}], ids=["page", "curl"]
)
def test_a_write_from_our_own_page_or_with_no_browser_headers_is_accepted(guarded, headers):
    app, db, started = guarded
    client = TestClient(app, base_url=OURS)
    need = {"key": "shop-plan", "title": "Plan"}
    db.run(
        "INSERT INTO passes (id, time, report) VALUES ('p', '2026-01-01', ?)",
        json.dumps({"needs_you": [need]}),
    )
    for path, kw in WRITES:
        if path == "/delegate":
            kw = {"data": {**kw["data"], "entry_id": views.entry_id(need)}}
        got = client.post(path, headers=headers, follow_redirects=False, **kw)
        assert got.status_code == 303
    assert delegated(db) == 1
    _wait(started)
    assert started == ["manual"]


def _wait(started):
    for _ in range(50):  # the sweep starts on its own thread
        if started:
            return
        time.sleep(0.02)


@pytest.mark.parametrize("headers", CROSS + [{}], ids=["origin", "fetch-site", "null", "phone"])
def test_the_phone_delegate_refuses_another_site_and_takes_a_client_with_no_browser_headers(
    guarded, headers
):
    app, db, _ = guarded
    db.run(
        "INSERT INTO passes (id, time, report) VALUES ('p', '2026-01-01T00:00:00Z', ?)",
        json.dumps({"needs_you": [{"title": "Plan", "key": "shop-plan"}]}),
    )
    body = {"repo": "", "pr": 0, "key": "shop-plan"}
    got = TestClient(app, base_url=OURS).post("/api/v1/delegate", json=body, headers=headers)
    assert got.status_code == (200 if not headers else 403)
    assert delegated(db) == (0 if headers else 1)
