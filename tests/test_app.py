"""What the app must keep true, with GitHub and the log store stubbed."""

# pylint: disable=unused-argument

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from fieldkit import mail, notify, runs
from fieldkit.pages import ago
from prwatch import config, lessons, recs, sweep, views, web
from prwatch.db import open_db
from prwatch.lessons import lesson_blocks
from prwatch.views import github_url
from prwatch.web import create_app

OWNER = "acme"


def found(n, title="Bump widget to 2"):
    return {
        "repo": f"{OWNER}/shop",
        "number": n,
        "title": title,
        "author": "renovate[bot]",
        "url": f"https://github.com/{OWNER}/shop/pull/{n}",
        "draft": False,
        "created": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
    }


def record(run="run-1", actions=None, report=None):
    body = {"actions": actions or [], "report": report or {"date": "2026-01-02"}}
    return {"_time": "2026-01-02T06:40:00Z", "id": run, "pass": json.dumps(body)}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", OWNER)
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_ACME", "t" * 8)  # not a real token's shape
    monkeypatch.setenv("PRWATCH_LOGS_URL", "http://logs.example.test")
    s = config.load()
    state = {"open": [found(1), found(2)], "ended": {}, "passes": [], "runs": [], "logs": True}

    def open_prs(owner, token):
        if state["open"] is None:
            raise TimeoutError("GitHub down")
        return [dict(p) for p in state["open"]]

    def pull(repo, number, token):
        end = state["ended"].get(number)
        if end == "error":
            raise TimeoutError("GitHub down")
        return {
            "repo": state.get("renamed", repo),
            "repo_id": state.get("ids", {}).get(repo, 1),
            "head_ref": "renovate/widget",
            "head_sha": "abc",
            "same_repo": True,
            "mergeable": "clean",
            "draft": False,
            "state": end or "open",
            "closed_at": "2026-01-03T00:00:00Z" if end else "",
            "merged_by": "someone" if end == "merged" else "",
            "title": "Bump widget to 2",
        }

    def logs_or_fail(key):
        def read(*args):
            if not state["logs"]:
                raise TimeoutError("log store down")
            return state[key]

        return read

    monkeypatch.setattr(sweep.github, "open_prs", open_prs)
    monkeypatch.setattr(sweep.github, "pull", pull)
    monkeypatch.setattr(sweep.github, "checks", lambda *a: ("green", ""))
    monkeypatch.setattr(sweep.logs, "passes", logs_or_fail("passes"))
    monkeypatch.setattr(sweep.logs, "loop_runs", logs_or_fail("runs"))
    return s, open_db(s.common.db_path), state


def states(db):
    return {r["number"]: r["state"] for r in db.all("SELECT number, state FROM prs")}


def test_a_pull_request_gone_from_the_open_list_gets_the_outcome_github_gives(env):
    s, db, state = env
    sweep.run(db, s)
    assert states(db) == {1: "open", 2: "open"}
    state["open"], state["ended"] = [found(1)], {2: "merged"}
    sweep.run(db, s)
    assert states(db) == {1: "open", 2: "merged"}
    assert db.one("SELECT merged_by FROM prs WHERE number = 2")["merged_by"] == "someone"


def test_a_failed_read_closes_nothing_and_is_not_a_success(env):
    s, db, state = env
    sweep.run(db, s)
    before = runs.last_success(db, sweep.DELIVERED)
    assert before > 0
    state["open"] = None
    run_id = sweep.run(db, s)
    assert states(db) == {1: "open", 2: "open"}
    assert db.one("SELECT status FROM runs WHERE id = ?", run_id)["status"] == "partial"
    assert runs.last_success(db, sweep.DELIVERED) == before


@pytest.fixture(name="sent")
def fixture_sent(monkeypatch):
    """The alerts that left, as (title, body), with Apple stubbed and one phone's answer."""
    out = []

    def send(urls, title, body, *args, **kwargs):
        out.append((title, body))
        return "sent", True

    monkeypatch.setattr(notify, "_send", send)
    return out


def test_one_failed_run_that_recovers_sends_nothing_and_two_in_a_row_send_one(env, sent):
    s, db, state = env
    github_up = state["open"]

    def outage(down):
        state["open"], state["logs"] = (None, False) if down else (github_up, True)
        return db.one("SELECT status FROM runs WHERE id = ?", sweep.run(db, s))["status"]

    assert [outage(d) for d in (True, False, True, False)] == ["failed", "success"] * 2
    assert not sent
    outage(True)
    runs.start(db)  # a restart cut this one off: it says nothing about the sources
    outage(True)
    assert sent == [
        (
            "Problem: the sweep failed",
            "Reason: 2 of its 2 sources failed. No more alerts about this until a sweep has worked.",
        )
    ]
    outage(True)
    assert len(sent) == 1
    outage(False)
    outage(True)
    outage(True)
    assert len(sent) == 2


def test_github_alone_failing_is_told_once_on_the_third_day(env, sent):
    s, db, state = env
    sweep.run(db, s)
    db.run("UPDATE runs SET started = datetime('now', '-7 days')")
    state["open"] = None
    for days in (4, 2):  # two apart: a clock change can put two a day apart on one date
        run_id = sweep.run(db, s)
        db.run("UPDATE runs SET started = datetime('now', ?) WHERE id = ?", f"-{days} days", run_id)
    assert not sent
    sweep.run(db, s)
    sweep.run(db, s)
    assert [title for title, _ in sent] == [f"Problem: github:{OWNER} has failed for 3 days"]


@pytest.mark.parametrize("where", ["start", "source"])
def test_a_crash_is_told_at_once_by_its_type_alone(env, sent, monkeypatch, where):
    s, db, state = env

    def full(*_a, **_k):
        raise sqlite3.OperationalError("disk full at /secret/path")

    with monkeypatch.context() as m:
        m.setattr(sweep.runs, where, full)
        with pytest.raises(sqlite3.OperationalError):
            sweep.run(db, s)
    assert sent == [("Problem: the sweep crashed", "OperationalError")]
    assert [r["status"] for r in db.all("SELECT status FROM runs")] == ["failed"] * (
        where == "source"
    )
    state["open"], state["logs"] = None, False
    sweep.run(db, s)  # one failed run, whatever crashed before it
    assert len(sent) == 1


def test_a_day_of_crashes_is_told_once_and_again_after_a_good_run(env, sent, monkeypatch):
    s, db, _ = env
    clock = {"now": datetime(2026, 1, 1)}
    monkeypatch.setattr(runs, "now", lambda: clock["now"].strftime(runs.FORMAT))

    def sweeps(n, crash):
        for _ in range(n):
            with monkeypatch.context() as m:
                if crash:
                    m.setattr(sweep.runs, "source", lambda *_a: 1 / 0)
                    with pytest.raises(ZeroDivisionError):
                        sweep.run(db, s)
                else:
                    sweep.run(db, s)
            clock["now"] += timedelta(minutes=15)
        titles = [title for title, _ in sent]
        sent.clear()
        return titles

    assert sweeps(96, crash=True) == ["Problem: the sweep crashed"]  # every run of one UTC day
    assert sweeps(4, crash=True) == ["Problem: the sweep is still crashing"]
    assert not sweeps(1, crash=False)
    assert sweeps(2, crash=True) == ["Problem: the sweep crashed"]


def test_an_outcome_that_cannot_be_read_leaves_the_pull_request_open(env):
    s, db, state = env
    sweep.run(db, s)
    state["open"], state["ended"] = [found(1)], {2: "error"}
    sweep.run(db, s)
    assert states(db)[2] == "open"


def test_an_account_with_no_open_pull_requests_is_still_a_good_read(env):
    s, db, state = env
    state["open"] = []
    sweep.run(db, s)
    assert runs.last_success(db, sweep.DELIVERED) > 0


def test_an_account_without_a_token_is_reported_not_read(env, monkeypatch):
    _, db, _ = env
    monkeypatch.delenv("PRWATCH_GITHUB_TOKEN_ACME")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_OTHER", "t" * 8)  # another account's token is not lent
    run_id = sweep.run(db, config.load())
    row = db.one("SELECT error FROM run_sources WHERE run_id = ? AND name LIKE 'github:%'", run_id)
    assert "no token" in row["error"]
    assert runs.last_success(db, sweep.DELIVERED) == 0


def test_a_pass_published_twice_is_stored_once_and_a_bad_record_is_skipped(env):
    s, db, state = env
    act = {"repo": f"{OWNER}/shop", "pr": 1, "action": "merged", "why": "green patch bump"}
    state["passes"] = [record(actions=[act]), record(actions=[act]), {"_time": "x", "pass": "{"}]
    run_id = sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM passes")["n"] == 1
    assert db.one("SELECT COUNT(*) n FROM actions")["n"] == 1
    assert db.one(
        "SELECT partial FROM run_sources WHERE run_id = ? AND name = 'loop records'", run_id
    )["partial"]


def test_start_and_finish_records_become_one_run(env):
    s, db, state = env
    state["runs"] = [
        {"_time": "2026-01-02T06:30:00Z", "run": "r1", "event": "start", "every_s": "21600"},
        {
            "_time": "2026-01-02T06:40:00Z",
            "run": "r1",
            "event": "finish",
            "outcome": "changed",
            "_msg": "merged 1",
            "duration_s": "600",
        },
        {"_time": "2026-01-02T07:00:00Z", "run": "r2", "event": "retire"},
    ]
    sweep.run(db, s)
    rows = db.all("SELECT * FROM loop_runs")
    assert len(rows) == 1
    assert (rows[0]["started"][:16], rows[0]["outcome"], rows[0]["duration_s"]) == (
        "2026-01-02T06:30",
        "changed",
        600,
    )


def test_pages_render_and_only_github_links_become_links(env):
    s, db, state = env
    report = {
        "date": "2026-01-02",
        "headline": "One thing needs you",
        "needs_you": [
            {
                "title": "shop#1 plan changes",
                "url": "javascript:alert(1)",
                "why": "<script>x</script>",
                "actions": [{"label": "Open", "url": f"https://github.com/{OWNER}/shop/pull/1"}],
                "command": "gh pr merge 1",
            }
        ],
    }
    act = {
        "repo": f"{OWNER}/shop",
        "pr": 1,
        "action": "fixed",
        "why": "renamed a key",
        "package": "widget",
    }
    state["passes"] = [record(actions=[act], report=report)]
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    home = client.get("/").text
    assert "shop#1 plan changes" in home and "gh pr merge 1" in home
    assert "javascript:" not in home and "<script>x" not in home
    for path in (
        "/prs",
        "/prs?who=loop&checks=green",
        "/history",
        "/history?package=widget",
        f"/pr/{OWNER}/shop/1",
        "/runs",
        "/newsletters",
        "/newsletters/run-1",
        "/lessons",
    ):
        assert client.get(path).status_code == 200, path
    assert "widget" in client.get("/lessons").text
    assert client.get(f"/pr/{OWNER}/shop/99").status_code == 404
    assert client.get("/health").json()["ok"] is True
    assert "prwatch_last_success_timestamp_seconds" in client.get("/metrics").text
    # the series every app shares
    assert "\nfieldkit_run_last_status" in client.get("/metrics").text
    assert "prwatch_open_last_success" not in client.get("/metrics").text  # the opener is off


def test_a_browser_gets_the_shared_not_found_page_and_other_clients_keep_json(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    browser = {"accept": "text/html,application/xhtml+xml"}
    for path in ("/nowhere", f"/pr/{OWNER}/shop/99", "/newsletters/none"):
        got = client.get(path, headers=browser)
        assert got.status_code == 404 and "Page not found" in got.text, path
    assert client.get("/nowhere").json() == {"detail": "Not Found"}
    assert client.get("/delegations").json() == []
    api = client.get("/api/v1/nowhere", headers=browser)
    assert api.status_code == 404 and "error" in api.json()


def test_a_missing_item_names_its_own_way_back(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    browser = {"accept": "text/html,application/xhtml+xml"}
    for path, said, label, back in (
        (f"/pr/{OWNER}/shop/99", "Pull request not found.", "Open Pull requests", "/prs"),
        ("/newsletters/none", "Newsletter not found.", "Open Newsletters", "/newsletters"),
    ):
        got = client.get(path, headers=browser)
        assert got.status_code == 404, path
        assert said in got.text and label in got.text and f'href="{back}"' in got.text, path


def test_small_helpers():
    # The log store writes nine digits of a second: the shared filter must read them.
    assert ago("2020-01-01T06:40:00.123456789Z").endswith("days ago")
    assert ago("2020-01-01 06:40:00").endswith("days ago")
    assert ago("nonsense") == "never"
    # An outcome the app does not know is still shown as gone wrong.
    old = "2020-01-01T06:40:00Z"
    assert views.pass_item({"outcome": "nothing", "finished": old})[0] == "ok"
    assert views.pass_item({"outcome": "odd", "finished": old})[0] == "bad"
    assert views.pass_item(None) == ("warn", "No pass on record")
    assert github_url("https://github.com/a/b") and not github_url("https://github.com.evil/x")
    assert lesson_blocks("# T\n\n## Repo\n- one\nplain") == [
        ("h1", "T"),
        ("h2", "Repo"),
        ("li", "one"),
        ("p", "plain"),
    ]


def test_settings_never_show_a_token(env):
    assert "tttt" not in repr(env[0])


def test_a_pass_with_a_report_in_the_wrong_shape_is_not_stored(env):
    s, db, state = env
    bad = [None, {"needs_you": "x"}, {"needs_you": [1]}, {"majors": [{"actions": "x"}]}]
    state["passes"] = [
        {
            "_time": "2026-01-02T06:40:00Z",
            "id": f"bad-{n}",
            "pass": json.dumps({"actions": [], "report": r}),
        }
        for n, r in enumerate(bad)
    ]
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM passes")["n"] == 0
    assert TestClient(create_app(s, db)).get("/").status_code == 200


def test_checks_are_unknown_when_they_could_not_be_read(env, monkeypatch):
    s, db, _ = env
    sweep.run(db, s)
    assert db.one("SELECT checks FROM prs WHERE number = 1")["checks"] == "green"

    def refused(*args):
        raise TimeoutError("GitHub down")

    monkeypatch.setattr(sweep.github, "checks", refused)
    sweep.run(db, s)
    assert db.one("SELECT checks FROM prs WHERE number = 1")["checks"] == ""
    assert "read in part" in TestClient(create_app(s, db)).get("/prs").text


def test_a_pull_request_the_search_still_lists_takes_the_state_its_own_read_gives(env):
    s, db, state = env
    state["ended"] = {2: "merged"}
    sweep.run(db, s)
    assert states(db) == {1: "open", 2: "merged"}


def test_a_source_that_was_not_read_is_named_on_the_page(env):
    s, db, state = env
    state["logs"] = False
    sweep.run(db, s)
    assert "loop records: not read" in TestClient(create_app(s, db)).get("/").text


def test_a_known_outcome_survives_a_failed_read_of_a_pull_request_still_listed(env):
    s, db, state = env
    state["ended"] = {2: "merged"}
    sweep.run(db, s)
    state["ended"] = {2: "error"}
    sweep.run(db, s)
    assert states(db)[2] == "merged"


def test_account_names_ignore_case(env, monkeypatch):
    s, db, _ = env
    assert s.token("ACME") == s.token("acme") != ""
    sweep.run(db, s)
    assert "shop#1" in TestClient(create_app(s, db)).get("/prs?owner=ACME").text


def test_the_last_action_of_a_pass_is_the_one_shown(env):
    s, db, state = env
    acts = [
        {"repo": f"{OWNER}/shop", "pr": 1, "action": a, "why": a + " it"}
        for a in ("fixed", "handed-over")
    ]
    state["passes"] = [record(actions=acts)]
    sweep.run(db, s)
    assert "handed-over: handed-over it" in TestClient(create_app(s, db)).get("/prs").text


def test_a_renamed_repository_leaves_one_row_and_keeps_its_history(env):
    s, db, state = env
    act = {"repo": f"{OWNER}/shop", "pr": 1, "action": "merged", "why": "ok"}
    state["passes"] = [record(actions=[act])]
    sweep.run(db, s)
    with db.tx() as c:
        c.execute("INSERT INTO delegations VALUES (?, 1, 'pr', '2026-01-02')", (f"{OWNER}/shop",))
        # The same delegation made later under the new name: the newer one is kept.
        c.execute("INSERT INTO delegations VALUES (?, 1, 'pr', '2026-01-09')", (f"{OWNER}/store",))
        c.execute("INSERT INTO delegations VALUES (?, 2, 'pr', '2026-01-02')", (f"{OWNER}/shop",))
    state["passes"], state["renamed"] = [], f"{OWNER}/store"
    state["open"] = [{**found(1), "repo": f"{OWNER}/store"}]
    sweep.run(db, s)
    # A report stored before the rename still names the old repository: its button is the
    # same delegation, shown as made and never recorded twice.
    client = TestClient(create_app(s, db), follow_redirects=False)
    old_name = {"repo": f"{OWNER}/shop", "pr": "2", "key": "pr"}
    assert client.post("/delegate", data=old_name).status_code == 303
    assert db.one("SELECT COUNT(*) n FROM delegations")["n"] == 2
    assert (f"{OWNER}/shop", 2, "pr") in web.create_app(s, db).state.delegated()
    with db.tx() as c:
        c.execute("UPDATE delegations SET time = '2026-01-02' WHERE pr = 2")
    kept = db.all("SELECT repo, pr, time FROM delegations ORDER BY pr")
    assert [tuple(r) for r in kept] == [
        (f"{OWNER}/store", 1, "2026-01-09"),
        (f"{OWNER}/store", 2, "2026-01-02"),
    ]
    assert [r["repo"] for r in db.all("SELECT repo FROM prs WHERE number = 1")] == [
        f"{OWNER}/store"
    ]
    assert db.one("SELECT repo FROM actions")["repo"] == f"{OWNER}/store"
    state["passes"] = [record(actions=[act])]  # the log store still names the old repository
    sweep.run(db, s)
    assert db.one("SELECT repo FROM actions")["repo"] == f"{OWNER}/store"


def test_a_pull_request_closed_before_a_rename_and_reopened_after_it_is_one(env):
    s, db, state = env
    act = {"repo": f"{OWNER}/shop", "pr": 1, "action": "closed", "why": "ok"}
    state["passes"] = [record(actions=[act])]
    sweep.run(db, s)
    state["open"], state["ended"] = [], {1: "closed", 2: "merged"}
    sweep.run(db, s)
    state["open"], state["ended"] = [{**found(1), "repo": f"{OWNER}/store"}], {}
    state["renamed"] = f"{OWNER}/store"
    sweep.run(db, s)
    assert [tuple(r) for r in db.all("SELECT repo, number, state FROM prs ORDER BY number")] == [
        (f"{OWNER}/store", 1, "open"),
        (f"{OWNER}/store", 2, "merged"),
    ]
    assert db.one("SELECT repo FROM actions")["repo"] == f"{OWNER}/store"


def test_a_row_stored_before_repository_ids_follows_a_rename_too(env):
    s, db, state = env
    sweep.run(db, s)
    db.run("UPDATE prs SET repo_id = NULL, state = 'closed' WHERE number = 2")
    state["open"] = [found(1)]
    sweep.run(db, s)  # the repository is read once more under the name it had
    state["open"] = [{**found(n), "repo": f"{OWNER}/store"} for n in (1, 2)]
    state["renamed"] = f"{OWNER}/store"
    sweep.run(db, s)
    assert [r["repo"] for r in db.all("SELECT repo FROM prs")] == [f"{OWNER}/store"] * 2


def test_a_new_repository_under_an_old_name_keeps_its_own_pull_requests(env):
    s, db, state = env
    sweep.run(db, s)
    db.run("UPDATE prs SET state = 'closed'")
    # shop became store, and another repository is called shop now
    state["ids"] = {f"{OWNER}/shop": 2}
    state["open"] = [{**found(1), "repo": f"{OWNER}/store"}, found(9)]
    sweep.run(db, s)
    assert db.get("renames", {}) == {}
    rows = db.all("SELECT repo, number, repo_id FROM prs WHERE state = 'open' ORDER BY number")
    assert [tuple(r) for r in rows] == [(f"{OWNER}/store", 1, 1), (f"{OWNER}/shop", 9, 2)]


def test_repository_names_ignore_case_and_the_lessons_account_has_its_token(env, monkeypatch):
    s, db, state = env
    act = {"repo": f"{OWNER.upper()}/Shop", "pr": 1, "action": "merged", "why": "ok"}
    state["passes"] = [record(actions=[act])]
    sweep.run(db, s)
    assert "merged: ok" in TestClient(create_app(s, db)).get("/prs").text
    monkeypatch.setenv("PRWATCH_LESSONS_REPO", "Notes/lessons")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_NOTES", "n" * 8)
    assert config.load().token("notes") == "n" * 8


def test_a_repository_moved_to_an_unwatched_account_keeps_its_name_and_gets_its_outcome(env):
    s, db, state = env
    sweep.run(db, s)
    state["open"], state["renamed"] = [], "elsewhere/mall"
    sweep.run(db, s)
    assert states(db) == {1: "open", 2: "open"}
    assert db.one("SELECT checks FROM prs WHERE number = 1")["checks"] == ""  # not read this time
    state["open"] = [found(1)]  # listed again, by now under another account's name
    sweep.run(db, s)
    assert db.one("SELECT COUNT(*) n FROM prs")["n"] == 2
    state["open"] = []
    state["ended"] = {1: "merged", 2: "closed"}
    sweep.run(db, s)
    assert {(r["repo"], r["number"], r["state"]) for r in db.all("SELECT * FROM prs")} == {
        (f"{OWNER}/shop", 1, "merged"),
        (f"{OWNER}/shop", 2, "closed"),
    }


def test_delegate_is_recorded_shown_and_listed_for_the_loop(env):
    s, db, state = env
    need = {"key": "shop-plan", "title": "shop#1 plan changes", "why": "w"}
    loose = {"title": "shop#2", "url": f"https://github.com/{OWNER}/shop/pull/2", "why": "w"}
    state["passes"] = [record(report={"date": "2026-01-02", "needs_you": [need, loose]})]
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    assert client.get("/").text.count("to the loop</button>") == 2
    assert f">{OWNER}/shop#2</span>" in client.get("/").text  # what the button hands over
    assert client.get("/delegations").json() == []
    form = {"repo": "", "pr": "0", "key": "shop-plan", "back": "/"}
    assert client.post("/delegate", data=form).status_code == 303
    pull = {"repo": f"{OWNER}/shop", "pr": "2", "key": "pr", "back": "//evil.example"}
    assert client.post("/delegate", data=pull).headers["location"] == "/"
    listed = client.get("/delegations").json()
    assert [(d["repo"], d["pr"], d["key"]) for d in listed] == [
        ("", 0, "shop-plan"),
        (f"{OWNER}/shop", 2, "pr"),
    ]
    home = client.get("/").text
    assert home.count("Delegated") == 2 and home.count("Delegate again") == 2
    assert "to the loop</button>" not in home
    assert "Delegated" in client.get(f"/pr/{OWNER}/shop/2").text
    shop = client.get(f"/pr/{OWNER}/shop/1").text
    # The pull request is named to a screen reader; the visible label stays short.
    assert f'aria-label="Delegate {OWNER}/shop#1 to the loop">Delegate to the loop<' in shop
    # One not acted on in a week has to be made again.
    with db.tx() as c:
        c.execute("UPDATE delegations SET time = '2020-01-01T00:00:00+00:00'")
    assert client.get("/delegations").json() == []
    assert "to the loop</button>" in client.get("/").text


def test_delegate_refuses_other_shapes(env):
    s, db, _ = env
    client = TestClient(create_app(s, db), follow_redirects=False)
    for form in (
        {"key": "Merge everything"},
        {"key": "pr", "repo": "acme/shop; rm", "pr": "1"},
        {"key": "pr", "repo": "acme/shop", "pr": "0"},
        {"key": "pr", "pr": "3"},
        {"key": "pr", "repo": "acme/shop", "pr": "x"},
    ):
        assert client.post("/delegate", data=form).status_code == 400, form
    assert db.one("SELECT COUNT(*) n FROM delegations")["n"] == 0


def test_a_report_item_names_what_the_button_sends():
    link = "https://github.com/acme/shop/pull/7"
    assert views.target({"key": "mam"}) == {"repo": "", "pr": 0, "key": "mam"}
    linked = views.target({"url": link + "#issuecomment-1"})
    assert linked == {"repo": "acme/shop", "pr": 7, "key": "pr"}
    plan = {"key": "plan", "repo": "acme/shop", "pr": 7}
    for url in (link, link + "/checks", link + "?w=1", "https://github.com/acme/shop/issues/7"):
        assert views.target({**plan, "url": url}) == plan, url
    assert views.target({"key": "Not A Key", "url": "https://example.com/acme/shop/pull/7"}) is None
    # Fields naming one pull request and a link to another: no button.
    assert views.target({"repo": "acme/other", "pr": 12, "url": link}) is None
    assert views.target({"repo": "ACME/shop", "pr": 7, "url": link})["pr"] == 7
    # So do fields with no link, and a link to anything but that pull request or issue.
    assert views.target(plan) is None
    for url in (
        "https://github.com/acme/shop/issues/8",
        "https://github.com/acme/other/issues/7",
        "https://github.com/acme/shop/actions/runs/7",
        "https://github.com/acme/shop",
        link + "/../8",
        "https://example.com/acme/shop/pull/7",
    ):
        assert views.target({**plan, "url": url}) is None, url
    assert views.target({**plan, "pr": True, "url": "https://github.com/acme/shop/issues/1"}) == {
        "repo": "",
        "pr": 0,
        "key": "plan",
    }


def test_a_recommendations_key_names_its_issue_and_a_link_has_to_agree():
    need = {"key": "rec-105-2", "repo": "acme/shop"}
    sent = {"repo": "acme/shop", "pr": 105, "key": "rec-2"}
    issue = "https://github.com/acme/shop/issues/"
    assert views.target(need) == sent
    assert views.target({**need, "pr": 105}) == sent
    assert views.target({**need, "url": issue + "105"}) == sent
    assert views.target({**need, "url": issue + "106"}) is None
    assert views.target({**need, "url": "https://github.com/acme/shop/actions"}) is None
    # Handed on as a pull request of its own, the entry is about that pull request.
    pull = {"pr": 9, "url": "https://github.com/acme/shop/pull/9"}
    assert views.target({**need, **pull}) == {"repo": "acme/shop", "pr": 9, "key": "rec-105-2"}


@pytest.mark.parametrize("number", ["0", "-1", "10000000", "1e999", "1.5", "true", '"1"', "null"])
def test_a_pass_with_an_action_on_no_real_number_is_skipped_and_the_rest_are_read(env, number):
    s, db, state = env
    act = {"repo": f"{OWNER}/shop", "pr": 1, "action": "merged", "why": "ok"}
    bad = record(run="run-2", actions=[act])
    bad["pass"] = bad["pass"].replace('"pr": 1', f'"pr": {number}')
    state["passes"] = [bad, record(actions=[{**act, "pr": 9999999}])]
    run_id = sweep.run(db, s)
    assert [r["id"] for r in db.all("SELECT id FROM passes")] == ["run-1"]
    assert [r["pr"] for r in db.all("SELECT pr FROM actions")] == [9999999]
    row = db.one(
        "SELECT error, partial FROM run_sources WHERE run_id = ? AND name = 'loop records'", run_id
    )
    assert row["error"] is None and row["partial"]


def test_a_press_for_a_pull_request_that_is_not_listed_is_refused(env):
    s, db, state = env
    need = {
        "key": "pr",
        "repo": "acme/other",
        "pr": 7,
        "url": "https://github.com/acme/other/pull/7",
        "title": "other#7",
        "why": "w",
    }
    state["passes"] = [record(report={"date": "2026-01-02", "needs_you": [need]})]
    state["ended"] = {2: "merged"}
    sweep.run(db, s)
    client = TestClient(create_app(s, db), follow_redirects=False)
    for repo, number, status in (
        (f"{OWNER}/shop", "1", 303),  # open
        ("acme/other", "7", 303),  # in the last report
        (f"{OWNER}/shop", "2", 404),  # merged
        (f"{OWNER}/shop", "99", 404),
        ("acme/nowhere", "1", 404),
    ):
        form = {"repo": repo, "pr": number, "key": "pr"}
        assert client.post("/delegate", data=form).status_code == status, form
    assert db.one("SELECT COUNT(*) n FROM delegations")["n"] == 2


BODY = """Survey of the window.

## Pull requests opened

| PR | What |
| --- | --- |
| #7 | Something |

---

## 1. Quiet the [resolver](https://example.test/x) logs

[someone abc123](https://github.com/acme/other/commit/abc123) did `this`.

**What it does.** Sets one field.

**What blocks it.** It needs a node change.

## 2. Swap the history app

**What it does.** Replaces one app with another.

---

| Commit | Verdict |
"""


def marked_item(kind, number, state, body=""):
    return {
        "kind": kind,
        "repo": f"{OWNER}/shop",
        "number": number,
        "title": f"{kind} {number}",
        "url": f"https://github.com/{OWNER}/shop/issues/{number}",
        "state": state,
        "created": f"2026-01-0{number}T00:00:00Z",
        "closed": "" if state == "open" else "2026-01-09T00:00:00Z",
        "body": body,
    }


def test_recommendations_show_decisions_open_pull_requests_and_what_is_done(env, monkeypatch):
    s, db, state = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    found_items = [
        marked_item("issue", 5, "open", BODY),
        marked_item("issue", 4, "closed", BODY),
        marked_item("pr", 3, "open"),
        marked_item("pr", 2, "merged"),
    ]
    asked = []

    def marked(owner, mark, token):
        asked.append((owner, mark))
        if state.get("survey_down"):
            raise TimeoutError("GitHub down")
        return [dict(i) for i in found_items]

    monkeypatch.setattr(sweep.github, "marked", marked)
    sweep.run(db, s)
    assert asked == [(OWNER, "survey")]

    got = web.recommendations(db)
    assert [d["title"] for d in got["waiting"][0]["decisions"]] == [
        "Quiet the resolver logs",
        "Swap the history app",
    ]
    assert got["waiting"][0]["decisions"][0]["paras"] == [
        ("", "someone abc123 did this."),
        ("What it does", "Sets one field."),
        ("What blocks it", "It needs a node change."),
    ]
    assert got["count"] == 2
    assert [i["number"] for i in got["open"]] == [3]
    assert [i["number"] for i in got["done"]] == [4, 2]

    page = TestClient(create_app(s, db)).get("/recommendations").text
    assert "Quiet the resolver logs" in page and "It needs a node change." in page
    assert "example.test" not in page  # an issue's links are not carried onto the page
    assert f'href="/pr/{OWNER}/shop/3"' in page

    # Each decision can be handed to the loop by its section number, and shows that it was.
    assert [d["n"] for d in got["waiting"][0]["decisions"]] == [1, 2]
    client = TestClient(create_app(s, db))
    assert 'name="key" value="rec-2"' in page and "Delegated" not in page
    form = {"repo": f"{OWNER}/shop", "pr": "5", "key": "rec-2", "back": "/recommendations"}
    sent = client.post("/delegate", data=form, follow_redirects=False)
    assert sent.headers["location"] == "/recommendations"
    assert [(d["pr"], d["key"]) for d in client.get("/delegations").json()] == [(5, "rec-2")]
    assert client.get("/recommendations").text.count("Delegated") == 1

    # A decision opens on a page of its own, with everything the survey wrote and the button.
    assert f'href="/recommendations/{OWNER}/shop/5/1"' in page
    one = client.get(f"/recommendations/{OWNER}/shop/5/1").text
    assert "Quiet the resolver logs" in one and "someone abc123 did this." in one
    assert "It needs a node change." in one and "Swap the history app" not in one
    assert 'name="key" value="rec-1"' in one and "example.test" not in one
    assert f'value="/recommendations/{OWNER}/shop/5/1"' in one
    assert "Delegated" in client.get(f"/recommendations/{OWNER}/shop/5/2").text
    for gone in ("5/3", "5/0", "4/1", "9/1"):  # no such section, a closed issue, no issue
        assert client.get(f"/recommendations/{OWNER}/shop/{gone}").status_code == 404

    # A failed read keeps what was known and is not taken for "nothing left to decide".
    state["survey_down"] = True
    run_id = sweep.run(db, s)
    assert web.recommendations(db)["count"] == 2
    row = db.one(
        "SELECT error FROM run_sources WHERE run_id = ? AND name = 'recommendations'", run_id
    )
    assert "TimeoutError" in row["error"]


def test_without_a_survey_configured_the_page_says_so(env):
    s, db, _ = env
    sweep.run(db, s)
    assert "No survey configured" in TestClient(create_app(s, db)).get("/recommendations").text


SAME = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}


def test_runs_is_the_shared_page_with_the_loop_passes_before_it(env):
    s, db, _ = env
    sweep.run(db, s)
    page = TestClient(create_app(s, db)).get("/runs").text
    assert page.index("Passes of the loop") < page.index("<th>Started</th><th>Trigger</th>")
    assert "records read." in page and 'action="/runs/now"' in page
    assert 'aria-current="page">Runs' in page and "This app&#39;s own reads" not in page


def test_read_now_starts_a_sweep_or_says_one_is_going(env, monkeypatch):
    s, db, _ = env
    inside, release = threading.Event(), threading.Event()

    def slow(*_a):
        inside.set()
        release.wait(5)
        return 1

    monkeypatch.setattr(sweep, "_run", slow)
    client = TestClient(create_app(s, db))
    got = client.post("/runs/now", headers=SAME, follow_redirects=False)
    assert got.status_code == 303 and got.headers["location"] == "/runs?run=started"
    assert inside.wait(5)
    try:
        again = client.post("/runs/now", headers=SAME, follow_redirects=False)
        assert again.headers["location"] == "/runs?run=busy"
    finally:
        release.set()
    assert client.post("/sweep", headers=SAME).status_code in (404, 405)  # the old path is gone


def test_start_is_false_while_another_sweep_holds_the_lock(env):
    s, db, _ = env
    with runs.only(db):
        assert sweep.start(db, s) is False
    assert db.one("SELECT COUNT(*) n FROM runs")["n"] == 0


def test_the_runs_status_line_shows_the_loops_last_pass_as_other_pages_do(env):
    s, db, _ = env
    client = TestClient(create_app(s, db))
    assert "No pass on record" in client.get("/runs").text
    assert "No pass on record" in client.get("/").text
    assert ">Run now</button>" in client.get("/").text and "Read now" not in client.get("/").text


EXAMPLE = (
    "[onedr0p 10cbfc8](https://github.com/onedr0p/home-ops/commit/"
    "10cbfc8bf2abbe5f74f8509d6b7ee1ebcb4879cb) — `feat(talos): quiet host dns logs`."
)


def test_sources_are_the_upstream_commits_and_pull_requests_a_text_links_to():
    assert recs.sources(EXAMPLE) == [
        {
            "creator": "onedr0p",
            "repo": "onedr0p/home-ops",
            "id": "10cbfc8",
            "url": "https://github.com/onedr0p/home-ops/commit/"
            "10cbfc8bf2abbe5f74f8509d6b7ee1ebcb4879cb",
            "subject": "feat(talos): quiet host dns logs",
        }
    ]
    several = (
        "[a 3f3f4a2](https://github.com/a/x/commit/3f3f4a2) deploys `miru` and"
        " [b](https://github.com/b/y/pull/42), [again](https://github.com/b/y/pull/42)."
    )
    assert [(s["repo"], s["id"], s["subject"]) for s in recs.sources(several)] == [
        ("a/x", "3f3f4a2", ""),  # backticks not straight after the link are no subject
        ("b/y", "#42", ""),
    ]
    for ignored in (
        "[x](https://gitlab.com/a/b/commit/3f3f4a2)",
        "[x](http://github.com/a/b/commit/3f3f4a2)",
        "[x](https://github.com/a/b/commit/3f3f4a2/file.py)",
        "[x](https://github.com/a/b/commit/3f3f4a2?x=1)",
        "[x](https://github.com/a/b/pull/4#top)",
        "[x](https://github.com/a/b/issues/4)",
        "[x](https://github.com/../b/commit/3f3f4a2)",
        "[x](https://github.com/a/b/commit/3f3f4a)",
        "[x](javascript:alert(1)//https://github.com/a/b/commit/3f3f4a2)",
        "[x](https://github.com.evil.test/a/b/commit/3f3f4a2)",
        "https://github.com/a/b/commit/3f3f4a2",
        "nothing linked here",
    ):
        assert not recs.sources(ignored), ignored
    assert not recs.sources("[x](https://github.com/Me/Shop/pull/4)", own="me/shop")


def test_a_decision_and_a_survey_pull_request_show_where_they_came_from(env, monkeypatch):
    s, db, _ = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    body = (
        f"## 1. Quiet the logs\n\n{EXAMPLE}\n\n**What it does.** Sets one field.\n\n"
        "## 2. Hostile\n\n[<b>x</b>](https://github.com/<b>/y/commit/3f3f4a2) — `<i>s</i>` and"
        " [ok](https://github.com/c/z/commit/abcdef1) — `<script>no</script>`.\n\n"
        "## 3. Nothing linked\n\nJust words.\n\n"
        "## 4. Two\n\n[a 2c553c0](https://github.com/a/x/commit/2c553c0) and"
        " [2abd126](https://github.com/a/x/commit/2abd126).\n\n**What it does.** Two.\n"
    )
    pr = marked_item("pr", 3, "open", "Came from [u](https://github.com/up/ops/pull/77).")
    monkeypatch.setattr(
        sweep.github, "marked", lambda *_a: [marked_item("issue", 5, "open", body), pr]
    )
    sweep.run(db, s)
    got = web.recommendations(db)["waiting"][0]["decisions"]
    assert got[0]["paras"] == [("What it does", "Sets one field.")]  # not said twice
    assert [x["id"] for x in got[1]["sources"]] == ["abcdef1"] and got[2]["sources"] == []
    assert got[3]["paras"] == [("What it does", "Two.")] and len(got[3]["sources"]) == 2
    assert got[1]["paras"]  # words beside the links stay

    client = TestClient(create_app(s, db))
    page = client.get("/recommendations").text
    href = '<a href="https://github.com/onedr0p/home-ops/commit/10cbfc8bf2abbe5f74f8509d6b7ee1ebcb4879cb" rel="noopener noreferrer">'
    link = f"{href}10cbfc8</a>"
    assert f"{href}From onedr0p/home-ops 10cbfc8</a></p>" in page
    assert (
        '<a href="https://github.com/up/ops/pull/77" rel="noopener noreferrer">From up/ops #77</a>'
        in page
    )
    # Each source says where it came from: one each for decisions 1 and 2, two for 4, and the
    # pull request's; none for section 3.
    assert page.count(">From ") == 5
    one = client.get(f"/recommendations/{OWNER}/shop/5/1").text
    assert f"<dt>Source</dt><dd>{link}</dd>" in one
    assert "<dd>onedr0p</dd>" in one and "<dd>onedr0p/home-ops</dd>" in one
    assert "<dd>feat(talos): quiet host dns logs</dd>" in one
    hostile = client.get(f"/recommendations/{OWNER}/shop/5/2").text
    assert "<script>" not in hostile and "&lt;script&gt;no&lt;/script&gt;" in hostile
    assert "<b>x</b>" not in hostile and "<i>" not in hostile
    assert "<dt>Source</dt>" not in client.get(f"/recommendations/{OWNER}/shop/5/3").text


def test_a_pass_that_finds_a_decision_already_done_settles_it_once(env, monkeypatch):
    s, db, state = env
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    item = {**marked_item("issue", 5, "open", BODY), "updated": "2026-01-01T00:00:00Z"}
    monkeypatch.setattr(sweep.github, "marked", lambda *a: [item])
    done = {"repo": f"{OWNER}/shop", "pr": 5, "action": "done", "why": "rec-2 done: on main"}
    left = {"repo": f"{OWNER}/shop", "pr": 5, "action": "left", "why": "rec-1 not built"}
    state["passes"] = [record(actions=[done, left])]
    sweep.run(db, s)
    assert web.recommendations(db)["count"] == 1
    assert [i["title"] for i in web.recommendations(db)["done"]] == ["Swap the history app"]

    # Put back by hand, it stays back when the same pass is read again.
    db.run("DELETE FROM settled")
    sweep.run(db, s)
    assert web.recommendations(db)["count"] == 2


def test_sign_out_shows_on_every_page_once_its_address_is_set(env, monkeypatch):
    s, db, _ = env
    browser = {"accept": "text/html"}
    assert "Sign out" not in TestClient(create_app(s, db)).get("/").text
    monkeypatch.setenv("PRWATCH_SIGN_OUT_URL", "https://id.example.test/out")
    client = TestClient(create_app(config.load(), db))
    for path in ("/", "/prs", "/runs", "/nowhere"):
        got = client.get(path, headers=browser).text
        assert 'href="https://id.example.test/out"' in got and "Sign out" in got, path
    tabs = client.get("/").text
    assert tabs.index(">Recommendations<") < tabs.index(">Runs<")  # Runs is the last tab


def test_a_restart_sweeps_only_when_a_scheduled_time_went_by(env, monkeypatch):
    _, db, _ = env
    monkeypatch.setenv("PRWATCH_SCHEDULE", "0 0 1 1 *")  # yearly, so none falls due mid-test
    s = config.load()
    started = []
    monkeypatch.setattr(web.scheduler, "start", lambda *a, **k: None)
    monkeypatch.setattr(
        web.threading,
        "Thread",
        lambda target, args, daemon: SimpleNamespace(start=lambda: started.append(args[2])),
    )
    create_app(s, db, start_scheduler=True)
    assert started == ["start"]  # a fresh volume
    sweep.run(db, s)
    create_app(s, db, start_scheduler=True)
    assert started == ["start"]  # the last sweep ran on time


def test_the_lessons_file_in_the_shared_block_shape_joins_a_run_of_list_lines():
    got = lessons.lesson_content("# Lessons\n\n## One\n- a\n* `b`\n\nwords\n\n- c\n")
    assert got == [
        {"type": "heading", "level": 2, "text": "One"},
        {"type": "list", "ordered": False, "items": ["a", "b"]},
        {"type": "paragraph", "text": "words"},
        {"type": "list", "ordered": False, "items": ["c"]},
    ]


def test_the_mails_button_opens_its_newsletter_on_a_phone_and_in_a_browser(env):
    s, db, _ = env
    run = "1767336000-4307"
    sweep.store_pass(db, record(run, report={"date": "2026-01-02", "headline": "That morning"}))
    client = TestClient(create_app(s, db))
    link = mail.open_link(s.common, f"/newsletters/{run}", f"newsletters/{run}")
    link = link[link.index("/open?") :]
    iphone = {"user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X)"}
    page = f"/newsletters/{run}"
    mobile = f"{page}?fk_open=newsletters%2F{run}"
    # A browser can always read the newsletter even if a different phone used the API.
    for version in (None, "0.4.4", "0.5.0"):
        if version:
            agent = {"user-agent": f"PRwatch/{version} (14; iOS 27.2)"}
            assert client.get("/api/v1/status", headers=agent).status_code == 200
        got = client.get(link, headers=iphone, follow_redirects=False)
        assert (got.status_code, got.headers["location"]) == (302, mobile)
    again = TestClient(create_app(s, db)).get(link, headers=iphone)
    assert "That morning" in again.text and "prwatch://open?" in again.text
    got = client.get(link, follow_redirects=False)
    assert got.headers["location"] == page
    assert "That morning" in client.get(link).text
    for to in ("https://elsewhere.example/", "//elsewhere.example/", ""):
        assert client.get("/open", params={"to": to}, follow_redirects=False).status_code == 400


def test_a_failed_sweep_is_in_the_metrics(env):
    s, db, _ = env
    runs.finish(db, runs.start(db, "manual"), status="failed", error="RuntimeError")
    got = TestClient(create_app(s, db)).get("/metrics").text
    assert 'fieldkit_run_last_status{status="failed"} 1' in got
    assert 'fieldkit_run_last_failure_timestamp_seconds{status="failed"}' in got


def test_legacy_marks_are_bound_only_when_the_issue_predates_them(tmp_path, monkeypatch, env):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE settled (repo TEXT COLLATE NOCASE, pr INTEGER, n INTEGER, "
            "time TEXT, PRIMARY KEY (repo, pr, n))"
        )
        c.executemany(
            "INSERT INTO settled VALUES (?, 5, ?, ?)",
            [
                (f"{OWNER}/shop", 1, "2026-01-03T00:00:00Z"),
                (f"{OWNER}/shop", 2, "2026-01-01T00:00:00Z"),
            ],
        )
    db = open_db(path)
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    item = {**marked_item("issue", 5, "open", BODY), "updated": "2026-01-02T00:00:00Z"}
    monkeypatch.setattr(sweep.github, "marked", lambda *a: [item])
    sweep.read_recommendations(db, env[0])
    first, second = web.recommendations(db)["waiting"][0]["decisions"]
    assert first["done"] and not second["done"] and second["review"]
    # Once known, section identity remains bound even if a later survey repeats its timestamp.
    item["body"] = BODY.replace("## 1. ", "## 1. Changed ")
    sweep.read_recommendations(db, env[0])
    assert web.recommendations(db)["count"] == 2
