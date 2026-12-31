"""What the reads from GitHub keep true, with its answers faked."""

# pylint: disable=unused-argument

import time

import pytest
from fieldkit import net
from prwatch import github, recs


@pytest.mark.parametrize("response", [None, net.Response(403, {}, b"Forbidden", 9, 1, 0)])
def test_checks_fall_back_to_workflow_runs_when_check_runs_are_refused(monkeypatch, response):
    def get(path, token, **params):
        if path.endswith("/check-runs"):
            e = net.StatusError("GET api.github.com: HTTP 403")
            e.status = 403
            e.response = response
            raise e
        if path.endswith("/actions/runs"):
            run = {"id": 1, "name": "ci", "status": "completed", "conclusion": "failure"}
            return {"total_count": 1, "workflow_runs": [run]}
        return {"total_count": 0, "statuses": []}

    monkeypatch.setattr(github, "_get", get)
    assert github.checks("acme/shop", "abc", "x") == ("red", "ci")


@pytest.mark.parametrize(
    "headers,body",
    [
        ({"x-ratelimit-remaining": "0"}, b""),
        ({"retry-after": "60"}, b""),
        ({}, b"Secondary RATE LIMIT"),
        ({}, b"abuse detection"),
    ],
)
def test_rate_limited_checks_cannot_turn_green_from_workflows(monkeypatch, headers, body):
    error = net.StatusError("GET api.github.com: HTTP 403")
    error.status = 403
    error.response = net.Response(403, headers, body, len(body), 1, 0)
    asked = []

    def get(path, token, **params):
        asked.append(path)
        if path.endswith("/check-runs"):
            raise error
        if path.endswith("/actions/runs"):
            run = {"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}
            return {"total_count": 1, "workflow_runs": [run]}
        return {"total_count": 0, "statuses": []}

    monkeypatch.setattr(github, "_get", get)
    with pytest.raises(net.StatusError) as failed:
        github.checks("acme/shop", "abc", "x")
    assert failed.value is error
    assert asked == ["repos/acme/shop/commits/abc/check-runs"]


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


@pytest.mark.parametrize("key", ["check_runs", "workflow_runs", "statuses"])
def test_a_new_failure_at_the_front_restarts_the_read(monkeypatch, key):
    if key == "statuses":
        passed = {"context": "lint", "state": "success"}
        failure = {"id": 101, "context": "new", "state": "failure"}
    else:
        passed = {"name": "ci", "status": "completed", "conclusion": "success"}
        failure = {"id": 101, "name": "new", "status": "completed", "conclusion": "failure"}
    rows = [{"id": n, **passed} for n in range(101)]
    pages = []

    def get(path, token, **params):
        if path.endswith("/check-runs"):
            if key == "workflow_runs":
                error = net.StatusError("GET api.github.com: HTTP 403")
                error.status = 403
                raise error
            if key == "statuses":
                return {"total_count": 0, "check_runs": []}
        if path.endswith("/status") and key != "statuses":
            return {"total_count": 0, "statuses": []}
        pages.append(params["page"])
        if len(pages) == 2:
            rows.insert(0, failure)  # page two now repeats the last check from page one
        return paged(key, rows)(params)

    monkeypatch.setattr(github, "_get", get)
    assert github.checks("acme/shop", "abc", "x") == ("red", "new")
    assert pages == [1, 2, 1, 2]


@pytest.mark.parametrize("change", ["duplicate", "changed_total", "extra"])
def test_unstable_checks_are_a_failed_read_after_one_retry(monkeypatch, change):
    rows = [
        {"id": n, "name": "ci", "status": "completed", "conclusion": "success"} for n in range(102)
    ]
    pages = []

    def get(path, token, **params):
        if path.endswith("/status"):
            return {"total_count": 0, "statuses": []}
        pages.append(params["page"])
        assert len(pages) <= 4  # continuing churn must not keep a sweep running
        answer = paged("check_runs", rows)(params)
        if change == "duplicate" and params["page"] == 2:
            answer["check_runs"][0] = rows[99]
        if change == "changed_total" and params["page"] == 1:
            answer["total_count"] = 103
        if change == "extra":
            answer["total_count"] = 101
        return answer

    monkeypatch.setattr(github, "_get", get)
    with pytest.raises(ValueError, match="check_runs"):
        github.checks("acme/shop", "abc", "x")
    assert pages == [1, 2, 1, 2]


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


def kept(monkeypatch, kind, body):
    """The text marked() keeps of one closed issue or pull request."""
    hit = {
        "id": 1,
        "repository_url": "https://api.github.com/repos/acme/shop",
        "number": 1,
        "title": "Survey",
        "html_url": "https://github.com/acme/shop/issues/1",
        "state": "closed",
        "created_at": "2026-01-01T00:00:00Z",
        "body": body,
    }
    lists = {k: paged("items", [hit] if k == f"is:{kind}" else []) for k in ("is:issue", "is:pr")}
    monkeypatch.setattr(github, "_get", lambda path, token, **p: lists[p["q"].split()[0]](p))
    got = github.marked("acme", "survey", "x")
    assert [i["kind"] for i in got] == [kind]
    return got[0]["body"]


def test_a_long_pull_request_text_is_kept_up_to_a_whole_line(monkeypatch):
    link = "[b](https://github.com/bo/ops/pull/77)"
    line = "One more line of notes.\n"
    body = f"From {link}.\n" + line * 3000
    got = kept(monkeypatch, "pr", body)
    assert github.PULL_BODY_MAX - len(line) <= len(got) <= github.PULL_BODY_MAX
    assert body.startswith(got + "\n")
    assert [s["id"] for s in recs.sources(got)] == ["#77"]


@pytest.mark.parametrize("extra", [0, 1])
def test_a_pull_request_text_is_whole_up_to_the_maximum(monkeypatch, extra):
    body = "x" * (github.PULL_BODY_MAX + extra)
    assert kept(monkeypatch, "pr", body) == "x" * github.PULL_BODY_MAX


def test_a_long_issue_text_is_kept_whole(monkeypatch):
    body = "## 1. Quiet the logs\n\n" + "One more line of notes.\n" * 3000
    assert kept(monkeypatch, "issue", body) == body


def test_the_sources_of_a_long_pull_request_text_are_read_quickly(monkeypatch):
    got = kept(monkeypatch, "pr", "[" * 65_000)
    assert len(got) == github.PULL_BODY_MAX
    began = time.perf_counter()
    assert not recs.sources(got)
    assert time.perf_counter() - began < 10  # a fraction of a second, with room for a slow runner


def test_open_pulls_skip_transferred_hits_before_the_account_reads_them(monkeypatch):
    hits = [
        {
            "id": number,
            "repository_url": f"https://api.github.com/repos/{repo}",
            "number": number,
            "title": "Review",
            "user": {"login": "test"},
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        for number, repo in enumerate(("acme-old/shop", "Acme/shop"), 1)
    ]
    page = paged("items", hits)
    monkeypatch.setattr(github, "_get", lambda path, token, **params: page(params))
    assert [p["repo"] for p in github.open_prs("acme", "x")] == ["Acme/shop"]


def test_survey_search_result_outside_its_account_cannot_receive_the_token(monkeypatch):
    hit = {
        "id": 1,
        "repository_url": "https://api.github.com/repos/outside/shop",
        "number": 1,
        "state": "open",
    }

    def get(path, token, **params):
        assert path == "search/issues"
        hits = [hit] if "is:issue" in params["q"] else []
        return {"total_count": len(hits), "items": hits}

    monkeypatch.setattr(github, "_get", get)
    assert not github.marked("acme", "survey", "x")
