"""The search box of every list: the server's searches run before a list is cut, and the lists
searched in the browser carry the box and the rows it reads."""

import json
import re
from pathlib import Path

import pytest
import test_phone
from fieldkit import design
from prwatch.config import BOTS, PREFIXES
from prwatch.lessons import lesson_content, lessons_matching
from prwatch.lines import whose
from test_phone import SURVEY, act, marked, pr, seed, survey

made, recs = test_phone.made, test_phone.recs

LESSONS = """# Lessons

## Terraform
- A replace in a plan always goes to a person.
- Café widgets need a second read
  before they are merged.

## Containers

Pin the digest.
"""


def rows(client, path, **query):
    got = client.get(path, params=query).json()
    assert got["total"] == len(got["items"])
    return got["items"]


def test_history_is_searched_past_its_first_page(made):
    client, db = made
    pr(
        db,
        "example/attic",
        3,
        "Café lamp to v2",
        "renovate[bot]",
        "2025-01-01T00:00:00Z",
    )
    act(db, 500, "2025-01-01T00:00:00Z", "example/attic", 3, "handed-over", "Old wiring")
    for n in range(120):
        act(
            db,
            n,
            "2026-01-02T00:00:00Z",
            "example/widgets",
            n + 10,
            "merged",
            "Checks passed",
        )
    assert "attic" not in client.get("/history").text
    assert client.get("/history?action=merged&q=attic").url.query == b"q=attic&did=merged"
    for q in ("CAFE lamp", "attic#3 wiring", "handed to you"):
        page = client.get("/history", params={"q": q}).text
        assert "example/attic#3" in page and "example/widgets#" not in page
        assert [a["pr"] for a in rows(client, "/api/v1/history", q=q)] == [3]
    assert not rows(client, "/api/v1/history", q="cafe checks")  # every word, in one row
    assert not rows(client, "/api/v1/history", q="deploy")
    db.run("UPDATE actions SET deploy = 'rolled out' WHERE pr = 3")
    assert [a["pr"] for a in rows(client, "/api/v1/history", q="deploy rolled")] == [3]
    more = client.get("/history", params={"q": "checks passed"}).text
    assert "q=checks+passed&amp;n=2" in more or "q=checks%20passed&amp;n=2" in more
    assert client.get("/api/v1/history", params={"q": "checks passed"}).json()["total"] == 120


def test_history_search_keeps_its_filter_and_finds_what_ended_without_the_loop(
    made,
):
    client, db = made
    seed(db)
    for n in range(60):
        pr(db, "example/shed", n + 100, "Paint", "someone", "2026-01-01T00:00:00Z")
    pr(db, "example/shed", 5, "Mend the roof", "someone", "2020-01-01T00:00:00Z")
    db.run("UPDATE prs SET state = 'merged', closed_at = created WHERE repo = 'example/shed'")
    assert "Mend the roof" not in client.get("/history").text
    assert "Mend the roof" in client.get("/history?q=ROOF").text
    page = client.get("/history?did=merged&q=sprocket").text
    assert '<input type="hidden" name="did" value="merged">' in page
    assert page.index('id="results"') < page.index('id="ended"')
    assert "q=sprocket" in page and "Flaky plan check" not in page


@pytest.mark.parametrize("path", ["/history", "/lessons"])
def test_a_search_that_finds_nothing_says_so_inside_the_part_it_swaps(made, path):
    client, db = made
    for filled in (False, True):
        if filled:
            seed(db)
        page = client.get(path, params={"q": "zzz"}).text
        assert 'data-live="results' in page and 'id="results"' in page
        assert "matches “zzz”" in page.split('id="results"')[1]


def test_lessons_keep_what_matches_under_its_heading(made):
    client, db = made
    seed(db)
    db.put("lessons", {"text": LESSONS, "read": "2026-01-02 12:00:00"})
    assert lessons_matching(" ", LESSONS) == LESSONS
    got = client.get("/api/v1/lessons", params={"q": "CAFE merged"}).json()
    assert [b["text"] for b in got["blocks"]] == [
        "Terraform",
        "Café widgets need a second read",
        "before they are merged.",
    ]
    assert got["packages"] == []
    whole = client.get("/api/v1/lessons", params={"q": "terraform"}).json()["content"]
    assert [b["type"] for b in whole] == ["heading", "list"] and len(whole[1]["items"]) == 2
    page = client.get("/lessons", params={"q": "digest"}).text
    assert "Pin the digest" in page and "Containers" in page and "Terraform" not in page
    assert client.get("/api/v1/lessons", params={"q": "planner"}).json()["packages"]


def test_a_long_path_in_a_lesson_breaks_inside_its_panel(made):
    client, db = made
    path = "tests/unit/test_widget.py::test_" + "sprocket_" * 6
    db.put("lessons", {"text": f"## One\n- Run `{path}`", "read": "2026-01-02 12:00:00"})
    panel = client.get("/lessons").text.split('id="results"')[1].split('<section class="')[1]
    classes = panel.split('"')[0].split()
    assert path in panel.split("</section>")[0]
    # The panel clips what runs past it, so one of its classes has to let a long word break.
    sheet = (Path(design.__file__).parent / "app.css").read_text(encoding="utf-8")
    rules = re.findall(r"^\.([\w-]+) \{([^}]*)\}", sheet, re.M)
    assert any("overflow-wrap: anywhere" in body for name, body in rules if name in classes)


def test_lessons_are_cut_by_block_under_the_headings_they_sit_below():
    text = (
        "# T\n\n## Alpha\nPlain words.\n\n## Beta\n- one\n  two\n- three\n\n## Alpha\nMore words."
    )
    assert lessons_matching("words", text) == "## Alpha\n\nPlain words.\n\n## Alpha\n\nMore words."
    assert lessons_matching("beta", text) == "## Beta\n\n- one\n  two\n- three"
    assert lessons_matching("one two", text) == "## Beta\n\n- one\n  two"
    assert lessons_matching("alpha three", text) == ""
    deep = "  ## Keys\n  - Rotate keys\n  - Pin images"
    assert lessons_matching("keys images", deep) == "  ## Keys\n\n  - Pin images"
    assert lessons_matching("rotate images", deep) == ""
    # what is left out of a numbered list does not renumber the rest
    left = lesson_content(lessons_matching("pin", "1. Pin a\n2. Skip\n3. Pin b"))
    assert [b.get("start", 1) for b in left] == [1, 3], left


def test_packages_are_searched_before_the_list_is_cut(made):
    client, db = made
    for n in range(40):
        for again in (0, 100):
            act(
                db,
                n + again,
                "2026-01-02T00:00:00Z",
                "example/w",
                n,
                "fixed",
                "x",
                package=f"p{n}",
            )
    act(
        db,
        300,
        "2026-01-02T00:00:00Z",
        "example/w",
        1,
        "fixed",
        "x",
        package="rare-hinge",
    )
    assert "rare-hinge" not in client.get("/lessons").text
    assert "rare-hinge" in client.get("/lessons?q=HINGE").text


def test_the_phone_searches_pulls_and_newsletters_on_the_server(made):
    client, db = made
    seed(db)
    for n in range(60):
        pr(db, "example/shed", n + 100, "Paint", "someone", "2020-01-01T00:00:00Z")
    assert [p["number"] for p in rows(client, "/api/v1/pulls", q="WIDGETS fail plan")] == [12]
    assert [p["number"] for p in rows(client, "/api/v1/pulls", q="layout conflict")] == [9]
    assert 'data-q="' in client.get("/prs").text
    assert rows(client, "/api/v1/pulls", q="layout sprocket") == []
    assert [d["day"] for d in rows(client, "/api/v1/newsletters", q="quiet 1 jan")] == [
        "2026-01-01"
    ]
    assert rows(client, "/api/v1/newsletters", q="zzz") == []


def test_the_lists_searched_in_the_browser_carry_the_box(recs):
    client, db = recs
    seed(db)
    survey(db, [marked("issue", 40, "open", "2026-01-01T00:00:00Z", SURVEY)])
    for path, name in (
        ("/prs", "prs"),
        ("/newsletters", "days"),
        ("/recommendations", "recs"),
    ):
        page = client.get(path).text
        assert f'data-find="{name}"' in page and f'id="{name}"' in page
    row = page.split('data-q="')[1].split('"')[0]
    assert "example/garden#40" in row and "Delegate" not in row
    done = [
        marked("pr", n, "merged", "2026-01-01T00:00:00Z", closed="2026-01-02") for n in range(130)
    ]
    survey(db, done)
    assert len(json.loads(client.get("/api/v1/recommendations").text)["processed"]) == 130


@pytest.mark.parametrize("size", [100, 5000])
def test_open_pulls_page_before_formatting_and_break_ties(made, size, monkeypatch):
    from prwatch import phone, views

    client, db = made
    with db.tx() as connection:
        connection.executemany(
            "INSERT INTO prs (repo, number, title, author, url, created, updated, first_seen, last_seen)"
            " VALUES ('example/shop', ?, 'test', 'a', '', '2026-01-02', '', '', '')",
            [(n,) for n in range(size, 0, -1)],
        )
    shown, searched = [], []
    real_lines = phone.pull_lines
    monkeypatch.setattr(views, "pull_words", lambda row: searched.append(row) or "")
    monkeypatch.setattr(phone, "pull_lines", lambda row: shown.append(row) or real_lines(row))
    for n in (1, 5):
        shown.clear()
        result = client.get("/api/v1/pulls", params={"page": n}).json()
        assert result["total"] == size
        expected = list(range((n - 1) * 50 + 1, min(n * 50, size) + 1))
        assert [r["number"] for r in result["items"]] == expected
        assert len(shown) == len(expected) and not searched


def test_exact_history_and_pull_filters_do_not_mix_repositories(made):
    client, db = made
    stamp = "2026-01-02T12:00:00Z"
    for i, repo in enumerate(("example/one", "example/two", "elsewhere/one")):
        pr(
            db,
            repo,
            7,
            "Garden",
            "a",
            stamp,
            head_ref="prwatch/fix",
            same_repo=i != 1,
            checks="red",
        )
        act(db, i, stamp, repo, 7, "fixed", "repair")
    act(db, 4, stamp, "example/one", 70, "fixed", "repair")
    found = rows(client, "/api/v1/history", repo="EXAMPLE/one", pr=7, q="repair")
    assert [(item["repo"], item["pr"]) for item in found] == [("example/one", 7)]
    assert client.get("/api/v1/history?pr=7").status_code == 400
    filters = {"owner": "EXAMPLE", "checks": "red", "q": "garden"}
    for author, repo in (("loop", "example/one"), ("hand-written", "example/two")):
        assert [r["repo"] for r in rows(client, "/api/v1/pulls", who=author, **filters)] == [repo]


def test_exact_history_accepts_only_positive_sqlite_numbers(made):
    client, _ = made
    path = "/api/v1/history"
    for number in (0, -1, 2**63, -(2**64), 10**80):
        response = client.get(path, params={"repo": "example/one", "pr": str(number)})
        assert response.status_code == 400, number
    assert not rows(client, path, repo="example/one", pr=2**63 - 1)


def test_author_filters_agree_with_the_rows_for_bots_and_forks(made):
    client, db = made
    names = (*BOTS, BOTS[0].upper(), "author")
    branches = ("fix", "fix/" + PREFIXES[0], PREFIXES[0].upper(), *PREFIXES)
    number = 0
    for author in names:
        for branch in branches:
            for same in (True, False):
                number += 1
                pr(
                    db,
                    "example/shop",
                    number,
                    "Garden",
                    author,
                    "2026-01-02T12:00:00Z",
                    head_ref=branch + "topic",
                    same_repo=same,
                )
    pulls = db.all("SELECT * FROM prs")
    for category in ("loop", "hand-written"):
        expected = {r["number"] for r in pulls if whose(r) == category}
        for search in ("", "garden"):
            got = rows(client, "/api/v1/pulls", who=category, q=search)
            assert {r["number"] for r in got} == expected
