"""Whether each thing a sweep reads still works, on every surface that says so."""

# pylint: disable=redefined-outer-name  # pytest fixtures are injected by name
from fastapi.testclient import TestClient
from prwatch import sweep
from prwatch.web import create_app
from test_app import OWNER, env

__all__ = ["env"]  # the fixture, used by name


def test_everything_a_sweep_reads_says_whether_it_works(env):
    s, db, state = env
    sweep.run(db, s)
    client = TestClient(create_app(s, db))
    assert "See each source" in client.get("/runs").text
    assert "loop records" in client.get("/runs/sources").text
    db.run("DELETE FROM run_sources")
    state["open"] = None
    sweep.run(db, s)
    found = {i["name"]: i for i in client.get("/api/v1/source-health").json()["items"]}
    assert found[f"github:{OWNER}"]["text"] == "The site did not answer at the last read."
    assert 'source="loop records",state="ok"} 1' in client.get("/metrics").text
