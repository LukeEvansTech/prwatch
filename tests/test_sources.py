"""How the source links of a survey's texts are read, how quickly, and how often."""

import time

import pytest
from fastapi.testclient import TestClient
from prwatch import config, recs, sweep
from prwatch.db import open_db
from prwatch.web import create_app

URL = "https://github.com/bo/ops/pull/77"
MAX = 300  # characters of a link's text, and of its address


def item(kind, number, body):
    return {
        "kind": kind,
        "repo": "acme/shop",
        "number": number,
        "title": f"{kind} {number}",
        "url": f"https://github.com/acme/shop/issues/{number}",
        "state": "open",
        "created": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
        "closed": "",
        "body": body,
    }


@pytest.fixture
def survey(tmp_path, monkeypatch):
    """The settings, the database and the items the next sweep finds."""
    monkeypatch.setenv("PRWATCH_DATA", str(tmp_path))
    monkeypatch.setenv("PRWATCH_OWNERS", "acme")
    monkeypatch.setenv("PRWATCH_GITHUB_TOKEN_ACME", "t" * 8)
    monkeypatch.setenv("PRWATCH_LOGS_URL", "https://logs.example.test")
    monkeypatch.setenv("PRWATCH_RECOMMEND", "survey")
    s = config.load()
    items = []
    monkeypatch.setattr(
        sweep.github, "repository", lambda repo, token: {"repo": repo, "repo_id": 1}
    )
    monkeypatch.setattr(sweep.github, "marked", lambda *a: [dict(i) for i in items])
    return s, open_db(s.common.db_path), items


@pytest.mark.parametrize("part", ["[", "[](", "[a](b", "[a](b) "])
def test_a_long_issue_text_is_read_quickly(part):
    text = (part * 65_000)[:65_000]
    began = time.perf_counter()
    got = recs.decisions(f"## 1. Quiet the logs\n\n{text}\n")
    assert time.perf_counter() - began < 10  # a fraction of a second, with room for a slow runner
    assert [(d["title"], d["sources"]) for d in got] == [("Quiet the logs", [])]
    assert got[0]["paras"]


def test_a_link_is_a_source_up_to_the_longest_text_and_address():
    assert [s["url"] for s in recs.sources(f"[{'x' * MAX}]({URL})")] == [URL]
    assert not recs.sources(f"[{'x' * (MAX + 1)}]({URL})")
    name = "x" * (MAX - len("https://github.com/bo//pull/77"))
    assert [s["repo"] for s in recs.sources(f"[a](https://github.com/bo/{name}/pull/77)")] == [
        f"bo/{name}"
    ]
    assert not recs.sources(f"[a](https://github.com/bo/{name}x/pull/77)")


def test_brackets_in_a_links_text():
    assert not recs.sources(f"[fix [logs] now]({URL})")
    # After a bracket that stays open, the link starts at the last one. The words before it stay.
    got = recs.decisions(f"## 1. Quiet the logs\n\n[fix [logs]({URL})\n")
    assert [s["url"] for s in got[0]["sources"]] == [URL]
    assert got[0]["paras"] == [("", "[fix logs")]


def test_an_item_whose_link_is_too_long_still_shows_without_the_source(survey):
    s, db, items = survey
    link = f"[{'x' * (MAX + 1)}]({URL})"
    items += [
        item("issue", 5, f"## 1. Quiet the logs\n\n{link}\n\n**What it does.** Sets one field.\n"),
        item("pr", 3, f"From {link}."),
    ]
    sweep.read_recommendations(db, s)
    client = TestClient(create_app(s, db))
    page = client.get("/recommendations").text
    assert "Quiet the logs" in page and "Sets one field." in page and "pr 3" in page
    assert ">From bo/ops" not in page
    one = client.get("/recommendations/acme/shop/5/1").text
    assert "Sets one field." in one and "<dt>Source</dt>" not in one
    assert f"<p>{link}</p>" in one and f'href="{URL}"' not in one  # its words, and no link
    got = client.get("/api/v1/recommendations").json()
    assert [d["sources"] for d in got["decisions"] + got["waiting"]] == [[], []]


def test_a_page_reads_a_text_again_only_after_it_changed(survey, monkeypatch):
    s, db, items = survey
    items += [
        item("issue", 5, f"## 1. Read once\n\n[a]({URL})\n\n**What it does.** One.\n"),
        item("pr", 3, f"Read once, from [b]({URL})."),
    ]
    sweep.read_recommendations(db, s)
    app = create_app(s, db)
    client = TestClient(app)
    first = client.get("/recommendations").text
    assert first.count(">From bo/ops #77</a>") == 2

    asked = []

    def noted(name, reader):
        def read(*args):
            asked.append(name)
            return reader(*args)

        return read

    for name in ("decisions", "sources"):
        monkeypatch.setattr(recs, name, noted(name, getattr(recs, name)))
    paths = ("/", "/recommendations", "/recommendations/acme/shop/5/1", "/api/v1/recommendations")
    for path in paths:
        assert client.get(path).status_code == 200
    assert not asked

    # Done is kept beside the text, so it shows at once and goes again.
    decision = recs.recommendations(db)["waiting"][0]["decisions"][0]
    app.state.settle("acme/shop", 5, 1, decision["decision_id"])
    assert recs.recommendations(db)["count"] == 0
    app.state.settle("acme/shop", 5, 1, decision["decision_id"], undo=True)
    assert recs.recommendations(db)["count"] == 1

    items[1]["body"] = "Now from [c](https://github.com/bo/ops/pull/78)."
    sweep.read_recommendations(db, s)
    asked.clear()
    assert ">From bo/ops #78</a>" in client.get("/recommendations").text
    assert not asked


def test_page_and_phone_use_saved_sources_for_a_large_survey(survey, monkeypatch):
    s, db, items = survey
    items.extend(item("pr", n, f"{n} [upstream]({URL})") for n in range(1, 2002))
    items.append(item("pr", 2002, "No links"))
    sweep.read_recommendations(db, s)
    saved = db.get("recommendations", {})["items"]
    assert saved[0]["sources"][0]["url"] == URL
    assert saved[-1]["sources"] == []

    def unexpected(*_args):
        pytest.fail("The survey already has the sources")

    monkeypatch.setattr(recs, "sources", unexpected)
    client = TestClient(create_app(s, db))
    for _ in range(2):
        assert client.get("/recommendations").text.count(f'href="{URL}"') == 2001
        waiting = client.get("/api/v1/recommendations").json()["waiting"]
        assert waiting[0]["sources"][0]["url"] == URL
        assert waiting[-1]["sources"] == []

    db.put("recommendations", {"items": items[:1]})  # a survey from before the upgrade
    assert recs.recommendations(db)["open"][0]["sources"] == []


def test_pages_use_saved_decisions_for_a_large_survey(survey, monkeypatch):
    s, db, items = survey
    for n in range(1, 2002):
        body = f"## 1. Choice {n}\n\n[link]({URL})\n\nOne paragraph."
        items.append(item("issue", n, body))
    items.append({**item("issue", 2002, "Finished"), "state": "closed"})
    sweep.read_recommendations(db, s)

    def unexpected(*_args):
        pytest.fail("The survey already has the decisions")

    with monkeypatch.context() as patch:
        patch.setattr(recs, "decisions", unexpected)
        for _ in range(2):
            got = recs.recommendations(db)
            assert got["count"] == 2001
            decision = got["waiting"][-1]["decisions"][0]
            assert decision["sources"][0]["url"] == URL
            assert decision["paras"] == [("", "One paragraph.")]
            assert got["done"][0]["number"] == 2002

    db.put("recommendations", {"items": items[:1]})
    old = recs.recommendations(db)["waiting"][0]["decisions"][0]
    assert old == got["waiting"][0]["decisions"][0]
