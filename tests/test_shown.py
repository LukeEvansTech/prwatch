"""A delegation records what the page showed when its button was pressed, and a press from a
page that is out of date is refused."""

import html
import json
import re

import pytest
from fastapi.testclient import TestClient
from prwatch import config, views
from prwatch.db import open_db
from prwatch.web import create_app

HEAD, MOVED = "a1" * 20, "b2" * 20
LINK = "https://github.com/acme/shop/pull/7"
FOUR = ("time", "repo", "pr", "key")
SURVEY = "## 1. Quiet the logs\n\nFirst words.\n\n## 2. Swap the app\n\nSecond words.\n"
FIRST_SECTION = SURVEY.split("## 2.", maxsplit=1)[0]


def plan(**kw):
    """The report's entry about pull request 7."""
    return {"key": "plan", "repo": "acme/shop", "pr": 7, "url": LINK, "title": "t", "why": "w"} | kw


@pytest.fixture(name="made")
def fixture_made(tmp_path, monkeypatch):
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "acme")
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    db = open_db(s.common.db_path)
    db.run(
        "INSERT INTO prs (repo, number, title, author, url, created, updated, first_seen,"
        " last_seen, head_sha) VALUES ('acme/shop', 7, 't', 'a', ?1, ?2, ?2, ?2, ?2, ?3)",
        LINK,
        "2026-01-01T00:00:00Z",
        HEAD,
    )
    survey(db, SURVEY)
    return TestClient(create_app(s, db), follow_redirects=False), db


def survey(db, body):
    issue = {"kind": "issue", "repo": "acme/shop", "number": 5, "title": "Survey", "body": body}
    issue |= {"url": "https://github.com/acme/shop/issues/5", "state": "open", "closed": ""}
    issue["created"] = "2026-01-01T00:00:00Z"
    db.put("recommendations", {"items": [issue], "read": "2026-01-02 12:00:00"})


def report(db, *needs):
    """The report of the newest pass."""
    n = db.one("SELECT COUNT(*) n FROM passes")["n"]
    db.run(
        "INSERT INTO passes (id, time, report) VALUES (?, ?, ?)",
        f"pass-{n}",
        f"2026-01-02T0{n}:00:00Z",
        json.dumps({"needs_you": needs}),
    )


def move(db, head):
    db.run("UPDATE prs SET head_sha = ? WHERE number = 7", head)


def forms(client, path, action="/delegate"):
    """What each button for an action on a page sends."""
    whole = rf'(?s)<form method="post" action="{re.escape(action)}".*?</form>'
    field = r'<input type="hidden" name="(\w+)" value="([^"]*)">'
    return [
        {k: html.unescape(v) for k, v in re.findall(field, form)}
        for form in re.findall(whole, client.get(path).text)
    ]


def stored(db):
    rows = db.all("SELECT repo, pr, key, revision, entry_id FROM delegations ORDER BY time")
    return [tuple(r) for r in rows]


def test_a_press_is_stored_with_the_head_commit_the_page_showed(made):
    client, db = made
    [form] = forms(client, "/pr/acme/shop/7")
    assert form == {
        "repo": "acme/shop",
        "pr": "7",
        "key": "pr",
        "revision": HEAD,
        "back": "/pr/acme/shop/7",
    }
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "pr", HEAD, "")]


def test_a_press_after_the_head_moved_is_refused_and_a_reload_makes_it_good(made):
    client, db = made
    [form] = forms(client, "/pr/acme/shop/7")
    move(db, MOVED)
    got = client.post("/delegate", data=form)
    assert got.status_code == 409 and views.STALE in got.text
    assert not stored(db)
    [form] = forms(client, "/pr/acme/shop/7")
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "pr", MOVED, "")]


def test_a_page_from_before_the_fields_is_refused_where_there_is_something_to_compare(made):
    client, db = made
    form = {"repo": "acme/shop", "pr": "7", "key": "pr"}
    assert client.post("/delegate", data=form).status_code == 409
    report(db, {"key": "shop-plan", "title": "t", "why": "w"})
    alone = {"repo": "", "pr": "0", "key": "shop-plan"}
    assert client.post("/delegate", data=alone).status_code == 409
    assert not stored(db)
    # No head commit on record: nothing to compare with, and none is stored.
    move(db, "")
    assert forms(client, "/pr/acme/shop/7") == [{**form, "back": "/pr/acme/shop/7"}]
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "pr", "", "")]


def test_a_revision_sent_when_none_is_on_record_is_kept(made):
    client, db = made
    [form] = forms(client, "/pr/acme/shop/7")
    move(db, "")
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "pr", HEAD, "")]


@pytest.mark.parametrize(
    "change",
    [
        {"why": "Another reason"},
        {"title": "Another title"},
        {"url": LINK + "/checks"},
        {"actions": [{"label": "Open", "url": LINK + "/files"}]},
    ],
)
def test_a_needs_you_entry_that_changed_is_refused(made, change):
    client, db = made
    report(db, plan())
    [form] = forms(client, "/")
    assert (form["revision"], form["entry_id"]) == (HEAD, views.entry_id(plan()))
    report(db, plan(**change))
    assert client.post("/delegate", data=form).status_code == 409
    assert not stored(db)
    [form] = forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "plan", HEAD, form["entry_id"])]


def test_a_needs_you_entry_is_refused_after_its_head_moved_or_once_it_is_gone(made):
    client, db = made
    linked = plan(key="", repo="", pr=None)  # its link alone names the pull request
    report(db, plan(), linked)
    pages = forms(client, "/")
    assert [f["key"] for f in pages] == ["plan", "pr"]
    move(db, MOVED)
    assert [client.post("/delegate", data=f).status_code for f in pages] == [409, 409]
    move(db, HEAD)
    report(db)
    # The pull request is still open, but the entry the button stood under is not there.
    assert [client.post("/delegate", data=f).status_code for f in pages] == [409, 409]
    assert not stored(db)


def test_the_same_entry_in_a_later_report_is_still_the_one_shown(made):
    client, db = made
    links = [{"label": "a", "url": LINK + "/files"}, {"label": "b", "url": LINK + "/checks"}]
    report(db, plan(why="One reason", actions=links))
    [form] = forms(client, "/")
    report(db, plan(why=" One \n reason ", actions=links[::-1]))
    assert client.post("/delegate", data=form).status_code == 303


def test_a_section_that_changed_is_refused(made):
    client, db = made
    page = "/recommendations/acme/shop/5/2"
    [form] = forms(client, page)
    assert form["key"] == "rec-2" and "entry_id" not in form
    survey(db, SURVEY.replace("Second words", "Other words"))
    assert client.post("/delegate", data=form).status_code == 409
    assert not stored(db)
    [now] = forms(client, page)
    assert now["revision"] != form["revision"]
    assert client.post("/delegate", data=now).status_code == 303
    assert stored(db) == [("acme/shop", 5, "rec-2", now["revision"], "")]


def test_a_needs_you_entry_about_a_section_sends_that_sections_revision(made):
    client, db = made
    report(db, {"key": "rec-5-2", "repo": "acme/shop", "title": "t", "why": "Not built"})
    [form] = forms(client, "/")
    [own] = forms(client, "/recommendations/acme/shop/5/2")
    assert form["key"] == "rec-2" and form["revision"] == own["revision"] != ""
    survey(db, SURVEY.replace("Second words", "Other words"))
    assert client.post("/delegate", data=form).status_code == 409


@pytest.mark.parametrize("body", [FIRST_SECTION, SURVEY.replace("## 2.", "## 3."), ""])
def test_a_report_lists_only_current_sections(made, body):
    client, db = made
    report(db, {"key": "rec-5-2", "repo": "acme/shop", "title": "t", "why": "w"})
    [form] = forms(client, "/")
    survey(db, body)
    assert not forms(client, "/")
    assert client.get("/api/v1/needs").json()["needs_you"][0]["delegate"] is None
    assert client.post("/delegate", data=form).status_code == 409
    assert not stored(db)


def test_a_report_offers_only_pending_decisions(made):
    client, db = made
    report(db, {"key": "rec-5-2", "repo": "acme/shop", "title": "t", "why": "w"})
    [form] = forms(client, "/")
    target = {"repo": "acme/shop", "pr": 5, "key": "rec-2"}
    done = {"repo": "acme/shop", "pr": 5, "n": 2, "decision_id": form["revision"]}
    assert client.post("/api/v1/recommendations/done", json=done).status_code == 200
    assert not forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 409
    assert client.post("/api/v1/delegate", json=target).status_code == 404
    assert not stored(db)
    assert client.post("/recommendations/done", data={**done, "undo": "1"}).status_code == 303
    assert forms(client, "/") == [form]


@pytest.mark.parametrize("tracked", [True, False])
def test_a_report_with_a_pull_link_uses_the_pull_requests_head(made, tracked):
    client, db = made
    report(db, plan(key="rec-5"))
    [form] = forms(client, "/")
    assert form["revision"] == HEAD
    if tracked:
        move(db, "")
    else:
        db.run("DELETE FROM prs WHERE number = 7")
    assert client.post("/delegate", data=form).status_code == 303
    assert stored(db) == [("acme/shop", 7, "rec-5", HEAD, form["entry_id"])]


def test_a_section_revision_needs_a_current_match(made):
    client, db = made
    report(db, {"key": "rec-5-2", "repo": "acme/shop", "title": "t", "why": "w"})
    [form] = forms(client, "/")
    db.put("recommendations", {"items": []})
    assert client.post("/delegate", data=form).status_code == 409
    assert not stored(db)


@pytest.mark.parametrize("path", ["/", "/recommendations/acme/shop/5/0", "/recommendations"])
def test_a_whole_issue_uses_the_same_revision_on_each_page(made, path):
    client, db = made
    report(db, {"key": "rec-5", "repo": plan()["repo"], "title": "t", "why": "w"})
    survey(db, "First\r\n\r\n**Second**.\r\n")
    [form] = forms(client, path)
    assert form["key"] == "rec"
    assert form["revision"] == views.fingerprint("Survey\nFirst\n\n**Second**.")
    assert client.post("/delegate", data={**form, "revision": ""}).status_code == 409
    survey(db, "First\n\nSecond.")
    assert client.post("/delegate", data=form).status_code == 409
    assert not stored(db)
    [new] = forms(client, path)
    assert new["revision"] == views.fingerprint("Survey\nFirst\n\nSecond.")
    assert client.post("/delegate", data=new).status_code == 303
    assert stored(db) == [(new["repo"], 5, "rec", new["revision"], new.get("entry_id", ""))]


def test_a_key_only_needs_a_current_listing(made):
    client, db = made
    need = {"key": "choice", "why": "w", "title": "t"}
    report(db, need)
    [form] = forms(client, "/")
    report(db)
    assert client.post("/delegate", data=form).status_code == 409
    assert client.post("/delegate", data={"key": "choice"}).status_code == 404
    assert not stored(db)
    report(db, need)
    assert client.post("/delegate", data=form).status_code == 303
    assert client.get("/delegations").json()[0]["entry_id"] == form["entry_id"]
    report(db)
    assert client.get("/delegations").json() == []


def test_a_feed_entry_keeps_its_target_and_reviewed_plan(made):
    client, db = made
    need = plan(key="pr", plan_id="c" * 64)
    report(db, need)
    [form] = forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 303
    [row] = client.get("/delegations").json()
    assert row["plan_id"] == need["plan_id"] and row["revision"] == HEAD
    for change in ({"key": "other"}, {"why": "changed"}, {"plan_id": "d" * 64}):
        report(db, {**need, **change})
        assert client.get("/delegations").json() == []
        assert client.post("/delegate", data=form).status_code == 409
    report(db, need)
    assert client.get("/delegations").json() == [row]
    report(db)
    assert client.get("/delegations").json() == []
    [direct] = forms(client, "/pr/acme/shop/7")
    assert client.post("/delegate", data=direct).status_code == 303
    assert client.get("/delegations").json()[0]["entry_id"] == ""


def test_report_actions_keep_their_label_role_link_and_command(made):
    client, db = made
    first = {"label": "Review", "url": LINK + "/files", "primary": True}
    other = {"label": "Checks", "url": LINK + "/checks"}
    need = plan(actions=[first, other], command="Review files")
    report(db, need)
    [form] = forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 303
    for change in (
        {"actions": [{**first, "url": other["url"]}, {**other, "url": first["url"]}]},
        {"actions": [{**first, "primary": False}, other]},
        {"actions": [{**first, "label": "Details"}, other]},
        {"url": first["url"], "actions": [{**first, "url": LINK}, other]},
        {"command": "Review checks"},
    ):
        report(db, {**need, **change})
        assert client.get("/delegations").json() == []
        assert client.post("/delegate", data=form).status_code == 409
    report(db, {**need, "actions": [other, first]})
    assert client.get("/delegations").json()[0]["entry_id"] == form["entry_id"]


@pytest.mark.parametrize("key", ["rec-5", "rec-5-2"])
def test_report_survey_revision_needs_a_current_match(made, key):
    client, db = made
    if key == "rec-5":
        survey(db, "One choice.")
    report(db, {"key": key, "repo": "acme/shop", "title": "Choice"})
    [form] = forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 303
    assert client.get("/delegations").json()[0]["revision"] == form["revision"]
    db.put("recommendations", {"items": []})
    assert client.post("/delegate", data=form).status_code == 409
    assert client.get("/delegations").json() == []


def test_report_and_feed_follow_pending_decisions(made):
    client, db = made
    report(db, {"key": "rec-5-2", "repo": "acme/shop", "title": "Choice"})
    [form] = forms(client, "/")
    done = {"repo": "acme/shop", "pr": 5, "n": 2, "decision_id": form["revision"]}
    assert client.post("/delegate", data=form).status_code == 303
    assert client.post("/api/v1/recommendations/done", json=done).status_code == 200
    assert client.get("/delegations").json() == []
    assert not forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 409
    assert client.post("/recommendations/done", data={**done, "undo": "1"}).status_code == 303
    assert forms(client, "/") == [form]
    survey(db, FIRST_SECTION)
    assert not forms(client, "/")
    assert client.get("/api/v1/needs").json()["needs_you"][0]["delegate"] is None
    assert client.post("/delegate", data=form).status_code == 409
    assert client.get("/delegations").json() == []


def test_a_pull_link_keeps_its_head_with_a_recommendation_key(made):
    client, db = made
    report(db, plan(key="rec-5"))
    [form] = forms(client, "/")
    assert form["revision"] == HEAD
    move(db, "")
    assert client.post("/delegate", data=form).status_code == 303
    assert client.get("/delegations").json()[0]["revision"] == HEAD


def test_the_phone_with_three_fields_works_as_before(made):
    client, db = made
    report(db, plan())
    for key in ("pr", "plan"):
        body = {"repo": "acme/shop", "pr": 7, "key": key}
        got = client.post("/api/v1/delegate", json=body)
        assert (got.status_code, got.json()["message"]) == (200, views.DELEGATED)
    assert sorted(stored(db)) == [
        ("acme/shop", 7, "plan", "", ""),
        ("acme/shop", 7, "pr", "", ""),
    ]
    # Existing clients still have their fields alongside the additive tokens.
    for button in (
        client.get("/api/v1/needs").json()["needs_you"][0]["delegate"],
        client.get("/api/v1/pulls").json()["items"][0]["delegate"],
    ):
        assert {"repo", "pr", "key", "label", "delegated_text"} <= set(button)


def test_the_phone_is_checked_on_what_it_sends(made):
    client, db = made
    report(db, plan())
    body = {"repo": "acme/shop", "pr": 7, "key": "plan"}
    shown = {"revision": HEAD, "entry_id": views.entry_id(plan())}
    for stale in ({"revision": MOVED}, {"entry_id": MOVED}, {**shown, "revision": MOVED}):
        got = client.post("/api/v1/delegate", json={**body, **stale})
        assert (got.status_code, got.json()) == (409, {"error": views.STALE}), stale
    for wrong, error in (
        ({"revision": None}, views.BODY),
        ({"entry_id": 7}, views.BODY),
        ({"revision": "main"}, views.NOT_HANDED),
        ({"revision": "a" * 65}, views.NOT_HANDED),
    ):
        got = client.post("/api/v1/delegate", json={**body, **wrong})
        assert (got.status_code, got.json()) == (400, {"error": error}), wrong
    assert not stored(db)
    for part in ({"revision": HEAD}, {"entry_id": shown["entry_id"]}, shown):
        assert client.post("/api/v1/delegate", json={**body, **part}).status_code == 200, part
    assert stored(db) == [("acme/shop", 7, "plan", *shown.values())]


def test_a_field_of_another_shape_is_refused_on_the_page(made):
    client, db = made
    form = {"repo": "acme/shop", "pr": "7", "key": "pr", "revision": "main"}
    assert client.post("/delegate", data=form).status_code == 400
    assert not stored(db)


def test_the_loop_reads_the_four_fields_as_before_and_the_two_new_ones(made):
    client, db = made
    report(db, plan())
    [form] = forms(client, "/")
    assert client.post("/delegate", data=form).status_code == 303
    [got] = client.get("/delegations").json()
    assert tuple(got) == (*FOUR, "revision", "entry_id")
    assert [got[k] for k in FOUR[1:]] == ["acme/shop", 7, "plan"] and got["time"]
    assert (got["revision"], got["entry_id"]) == (HEAD, views.entry_id(plan()))


def test_a_database_without_the_columns_gets_them_and_keeps_its_rows(made):
    _, db = made
    with db.tx() as c:
        c.execute("DROP TABLE delegations")
        c.execute(
            "CREATE TABLE delegations (repo TEXT NOT NULL COLLATE NOCASE, pr INTEGER NOT NULL,"
            " key TEXT NOT NULL, time TEXT NOT NULL, PRIMARY KEY (repo, pr, key))"
        )
        c.execute("INSERT INTO delegations VALUES ('acme/shop', 7, 'pr', '2099-01-01')")
        c.execute("INSERT INTO delegations VALUES ('', 0, 'shop-plan', '2099-01-02')")
    for _ in range(2):  # the second start finds the columns there
        db = open_db(db.path)
        assert stored(db) == [("acme/shop", 7, "pr", "", ""), ("", 0, "shop-plan", "", "")]
    client = TestClient(create_app(config.load(), db), follow_redirects=False)
    assert client.get("/delegations").json()[0] == {
        "time": "2099-01-01",
        "repo": "acme/shop",
        "pr": 7,
        "key": "pr",
        "revision": "",
        "entry_id": "",
    }
    [form] = forms(client, "/pr/acme/shop/7")  # pressed again, an old row takes what was shown
    assert client.post("/delegate", data=form).status_code == 303
    assert ("acme/shop", 7, "pr", HEAD, "") in stored(db)


def test_the_phone_can_echo_exactly_what_the_person_saw(made):
    client, db = made
    report(db, plan())

    def body(row):
        return {
            k: v
            for k, v in row["delegate"].items()
            if k in ("repo", "pr", "key", "revision", "entry_id")
        }

    pull = body(client.get("/api/v1/pulls").json()["items"][0])
    need = body(client.get("/api/v1/needs").json()["needs_you"][0])
    assert pull["revision"] == need["revision"] == HEAD
    assert need["entry_id"] == views.entry_id(plan())
    report(db, plan(why="A different reason"))
    assert client.post("/api/v1/delegate", json=need).status_code == 409
    move(db, MOVED)
    assert client.post("/api/v1/delegate", json=pull).status_code == 409
    assert not stored(db)
    refreshed = body(client.get("/api/v1/pulls").json()["items"][0])
    assert client.post("/api/v1/delegate", json=refreshed).status_code == 200
    assert stored(db) == [("acme/shop", 7, "pr", MOVED, "")]
