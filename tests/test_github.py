"""What the reads from GitHub keep true, with its answers faked."""

# pylint: disable=unused-argument

import pytest
from fieldkit import net
from prwatch import github


def test_checks_fall_back_to_workflow_runs_when_check_runs_are_refused(monkeypatch):
    def get(path, token, **params):
        if path.endswith("/check-runs"):
            e = net.StatusError("GET api.github.com: HTTP 403")
            e.status = 403
            raise e
        if path.endswith("/actions/runs"):
            run = {"id": 1, "name": "ci", "status": "completed", "conclusion": "failure"}
            return {"total_count": 1, "workflow_runs": [run]}
        return {"total_count": 0, "statuses": []}

    monkeypatch.setattr(github, "_get", get)
    assert github.checks("acme/shop", "abc", "x") == ("red", "ci")


def test_a_stale_check_is_not_a_pass(monkeypatch):
    def get(path, token, **params):
        if path.endswith("/check-runs"):
            run = {"id": 1, "name": "ci", "status": "completed", "conclusion": "stale"}
            return {"total_count": 1, "check_runs": [run]}
        return {"total_count": 0, "statuses": []}

    monkeypatch.setattr(github, "_get", get)
    assert github.checks("acme/shop", "abc", "x")[0] == "red"


def paged(key, entries):
    """GitHub's answer to one page of a list."""

    def answer(params):
        end = params["page"] * params["per_page"]
        return {"total_count": len(entries), key: entries[end - params["per_page"] : end]}

    return answer


@pytest.mark.parametrize("last", ["check-runs", "status"])
def test_a_failure_after_the_first_hundred_checks_counts(monkeypatch, last):
    good = [
        {"id": n, "name": "ci", "status": "completed", "conclusion": "success"} for n in range(230)
    ]
    marks = [{"id": n, "context": "lint", "state": "success"} for n in range(230)]
    if last == "check-runs":
        good[-1] = {**good[-1], "name": "late", "conclusion": "failure"}
    else:
        marks[-1] = {"id": 229, "context": "late", "state": "failure"}
    lists = {"check-runs": paged("check_runs", good), "status": paged("statuses", marks)}
    monkeypatch.setattr(github, "_get", lambda path, token, **p: lists[path.rsplit("/", 1)[1]](p))
    assert github.checks("acme/shop", "abc", "x") == ("red", "late")


def test_a_survey_older_than_the_newest_hundred_is_read_and_each_entry_once(monkeypatch):
    hits = [
        {
            "id": n,
            "repository_url": "https://api.github.com/repos/acme/shop",
            "number": n,
            "title": "Survey",
            "html_url": f"https://github.com/acme/shop/issues/{n}",
            "state": "closed",
            "created_at": "2026-01-01T00:00:00Z",
        }
        for n in range(150)
    ]
    hits.insert(100, hits[99])  # a new one pushed the last of page one onto page two
    answers = {"is:issue": paged("items", hits), "is:pr": paged("items", [])}
    monkeypatch.setattr(github, "_get", lambda path, token, **p: answers[p["q"].split()[0]](p))
    got = github.marked("acme", "survey", "x")
    assert [i["number"] for i in got] == list(range(150))


def test_a_list_too_long_to_read_whole_is_a_failed_read(monkeypatch):
    long = paged("items", [{"id": n} for n in range(1001)])
    monkeypatch.setattr(github, "_get", lambda path, token, **p: long(p))
    with pytest.raises(ValueError, match="more items than"):
        github.open_prs("acme", "x")


def test_an_empty_page_before_the_end_is_a_failed_read(monkeypatch):
    good = [
        {"id": n, "name": "ci", "status": "completed", "conclusion": "success"} for n in range(100)
    ]
    lists = {
        "check-runs": lambda p: {"total_count": 150, "check_runs": good if p["page"] == 1 else []},
        "status": paged("statuses", []),
    }
    monkeypatch.setattr(github, "_get", lambda path, token, **p: lists[path.rsplit("/", 1)[1]](p))
    with pytest.raises(ValueError, match="100 of 150 check_runs"):
        github.checks("acme/shop", "abc", "x")
