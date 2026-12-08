"""Web console tests against a COPY of a data folder (no LLM, no Chrome, no runs that touch the network).

    .venv/bin/python -m pytest tests/test_web.py -q
"""
from __future__ import annotations

import importlib
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import pytest

SRC = Path(os.environ.get("APPLYPILOT_SRC", Path.home() / ".applypilot"))
pytest.importorskip("fastapi")


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    data = tmp_path_factory.mktemp("data")
    for name in ("searches.yaml", "profile.json", "employers.yaml"):
        if (SRC / name).exists():
            shutil.copy(SRC / name, data / name)
    src = sqlite3.connect(f"file:{SRC / 'applypilot.db'}?mode=ro", uri=True)
    out = sqlite3.connect(data / "applypilot.db")
    src.backup(out)
    out.close()
    src.close()
    os.environ["APPLYPILOT_DIR"] = str(data)
    for mod in [m for m in sys.modules if m.split(".")[0] in ("applypilot", "applypilot_web")]:
        del sys.modules[mod]
    app_mod = importlib.import_module("applypilot_web.app")
    c = TestClient(app_mod.app, base_url="http://127.0.0.1:8765")
    c.data = data
    html = c.get("/").text
    c.headers["X-CSRF-Token"] = re.search(r'name="csrf" content="([^"]+)"', html).group(1)
    yield c


def test_pages(client):
    for path in ["/", "/runs"] + [f"/q/{k}" for k in client.get("/api/counts").json()["counts"]]:
        assert client.get(path).status_code == 200, path


def test_guards(client):
    from fastapi.testclient import TestClient

    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    bare = TestClient(client.app, base_url="http://127.0.0.1:8765")
    assert bare.post("/api/act", json={}).status_code == 403          # no CSRF token
    assert client.get("/file", params={"path": "/etc/passwd"}).status_code == 404


def test_reject_and_undo(client):
    db = sqlite3.connect(client.data / "applypilot.db")
    url = db.execute("SELECT url FROM jobs WHERE fit_score >= 7 AND review_status IS NULL "
                     "AND applied_at IS NULL LIMIT 1").fetchone()
    if not url:
        pytest.skip("no reviewable job")
    url = url[0]
    before = client.get("/api/counts").json()["counts"]
    r = client.post("/api/act", json={"urls": [url], "action": "reject", "reason": "salary", "queue": "review"})
    assert r.json()["done"] == 1
    row = db.execute("SELECT review_status, rejected_stage, reject_reason FROM jobs WHERE url=?", (url,)).fetchone()
    assert row == ("rejected", "review", "salary")
    assert client.get("/api/counts").json()["counts"]["rejected"] == before["rejected"] + 1
    assert client.get("/job", params={"url": url, "queue": "rejected"}).status_code == 200
    assert client.post("/api/act", json={"urls": [url], "action": "undo"}).json()["done"] == 1
    assert db.execute("SELECT review_status FROM jobs WHERE url=?", (url,)).fetchone()[0] is None
    bad = client.post("/api/act", json={"urls": ["https://nope"], "action": "approve"}).json()
    assert bad["errors"] == ["https://nope: not in the database"]


def test_run_validation_and_pdf_run(client):
    r = client.post("/api/runs", json={"kind": "apply", "opts": {"limit": 99}})
    assert r.status_code == 409 and "limit" in r.json()["error"]
    assert client.post("/api/runs", json={"kind": "bogus"}).status_code == 409
    rid = client.post("/api/runs", json={"kind": "pdf", "opts": {}}).json()["id"]
    for _ in range(120):
        if client.get("/api/counts").json()["active_run"] is None:
            break
        time.sleep(0.5)
    rec = sqlite3.connect(client.data / "web.db").execute("SELECT status FROM runs WHERE id=?", (rid,)).fetchone()
    assert rec[0] == "ok"
    assert client.get(f"/runs/{rid}").status_code == 200
