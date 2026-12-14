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


def test_header_run_indicator(client):
    r = client.get("/api/counts").json()
    assert "last_run" in r and "active_run" in r
    html = client.get("/").text
    assert 'id="active-run"' in html
    if r["last_run"]:
        assert f'/runs/{r["last_run"]["id"]}' in html
        assert set(r["last_run"]) == {"id", "label", "status", "ended_at"}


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


def test_reject_reason_free_text_edit_and_suggestions(client):
    """Local patch #38: free-text reasons, edit after rejecting, undo, suggestions."""
    db = sqlite3.connect(client.data / "applypilot.db")
    row = db.execute("SELECT url FROM jobs WHERE review_status IS NULL AND applied_at IS NULL LIMIT 2").fetchall()
    if len(row) < 2:
        pytest.skip("need two undecided jobs")
    a, b = row[0][0], row[1][0]
    reason = "  wants   on-call\n24/7 "
    r = client.post("/api/act", json={"urls": [a, b], "action": "reject", "reason": reason, "queue": "enrich"})
    assert r.json()["done"] == 2
    assert db.execute("SELECT reject_reason FROM jobs WHERE url=?", (a,)).fetchone()[0] == "wants on-call 24/7"

    # learned reason is suggested first, presets still offered
    sugg = client.get("/api/reasons").json()["reasons"]
    assert "wants on-call 24/7" in sugg and "posting closed" in sugg
    unused = [x for x in sugg if x == "posting closed" or x == "duplicate"]
    assert sugg.index("wants on-call 24/7") < min(sugg.index(x) for x in unused)  # used before unused presets
    page = client.get("/q/rejected").text
    assert 'id="reason-list"' in page and 'value="wants on-call 24/7"' in page and 'data-act="reason"' in page
    assert 'class="reason-edit"' in client.get("/job", params={"url": a, "queue": "rejected"}).text

    # edit the reason on one rejected job; stage is kept; undo restores the old reason
    stage = db.execute("SELECT rejected_stage FROM jobs WHERE url=?", (a,)).fetchone()[0]
    assert stage
    assert client.post("/api/act", json={"urls": [a], "action": "reason", "reason": "commute",
                                         "queue": "rejected"}).json()["done"] == 1
    assert db.execute("SELECT review_status, rejected_stage, reject_reason FROM jobs WHERE url=?",
                      (a,)).fetchone() == ("rejected", stage, "commute")
    assert client.post("/api/act", json={"urls": [a], "action": "undo"}).json()["done"] == 1
    assert db.execute("SELECT reject_reason FROM jobs WHERE url=?", (a,)).fetchone()[0] == "wants on-call 24/7"

    # empty reason clears it; 'reason' on a non-rejected job is refused
    client.post("/api/act", json={"urls": [b], "action": "reason", "reason": "", "queue": "rejected"})
    assert db.execute("SELECT reject_reason FROM jobs WHERE url=?", (b,)).fetchone()[0] is None
    other = db.execute("SELECT url FROM jobs WHERE review_status IS NULL LIMIT 1").fetchone()[0]
    bad = client.post("/api/act", json={"urls": [other], "action": "reason", "reason": "x"}).json()
    assert bad["done"] == 0 and "not rejected" in bad["errors"][0]

    # long reasons are capped
    client.post("/api/act", json={"urls": [b], "action": "reason", "reason": "y" * 500, "queue": "rejected"})
    assert len(db.execute("SELECT reject_reason FROM jobs WHERE url=?", (b,)).fetchone()[0]) == 200
    for u in (a, b):  # leave the copy as found for later tests
        client.post("/api/act", json={"urls": [u], "action": "clear"})


def test_wage_floor_setting(client):
    path = client.data / "searches.yaml"
    if not path.exists():
        pytest.skip("no searches.yaml in the data folder")
    original = client.get("/api/settings").json()["min_salary"]
    comments = [l for l in path.read_text().splitlines() if l.lstrip().startswith("#")]
    db = sqlite3.connect(client.data / "applypilot.db")

    assert client.post("/api/settings", json={"min_salary": "abc"}).status_code == 400
    assert client.post("/api/settings", json={"min_salary": -5}).status_code == 400
    assert client.post("/api/settings", json={}).status_code == 400

    r = client.post("/api/settings", json={"min_salary": "$10,000,000"}).json()
    assert r["ok"] and r["min_salary"] == 10_000_000 and r["previous"] == original
    assert "min_salary: 10000000" in path.read_text()
    assert [l for l in path.read_text().splitlines() if l.lstrip().startswith("#")] == comments
    assert client.get("/api/settings").json()["min_salary"] == 10_000_000
    assert "$10,000,000" in client.get("/").text
    low = db.execute("SELECT COUNT(*) FROM jobs WHERE score_reasoning LIKE 'LOW_WAGE:%'").fetchone()[0]
    posted = db.execute("SELECT COUNT(*) FROM jobs WHERE salary_max IS NOT NULL AND applied_at IS NULL").fetchone()[0]
    assert (low > 0) == (posted > 0)

    r = client.post("/api/settings", json={"min_salary": 0}).json()
    assert r["ok"] and r["min_salary"] == 0 and r["restored"] >= r["demoted"]
    assert db.execute("SELECT COUNT(*) FROM jobs WHERE score_reasoning LIKE 'LOW_WAGE:%'").fetchone()[0] == 0
    assert ">off<" in client.get("/").text

    r = client.post("/api/settings", json={"min_salary": "150k"}).json()
    assert r["min_salary"] == 150_000
    client.post("/api/settings", json={"min_salary": original})
    assert client.get("/api/settings").json()["min_salary"] == original


def test_wage_floor_appended_when_missing(client, tmp_path, monkeypatch):
    from applypilot import config
    from applypilot_web import settings

    p = tmp_path / "searches.yaml"
    p.write_text("# keep me\nqueries:\n  - query: x\n    min_salary: 5\n")
    monkeypatch.setattr(config, "SEARCH_CONFIG_PATH", p)
    db = sqlite3.connect(client.data / "applypilot.db")
    try:
        r = settings.set_min_salary(90000, db)
        assert r["min_salary"] == 90000
        text = p.read_text()
        assert text.startswith("# keep me\n") and "    min_salary: 5" in text and text.endswith("min_salary: 90000\n")
    finally:
        monkeypatch.undo()
        settings.set_min_salary(settings.get_min_salary(), db)


def test_salary_ask_bump_setting(client):
    """Patch #45: salary_ask_bump is editable from the console and written to searches.yaml."""
    path = client.data / "searches.yaml"
    if not path.exists():
        pytest.skip("no searches.yaml in the data folder")
    floor = client.get("/api/settings").json()["min_salary"]
    comments = [l for l in path.read_text().splitlines() if l.lstrip().startswith("#")]
    assert client.get("/api/settings").json()["salary_ask_bump"] >= 0
    assert 'name="salary_ask_bump"' in client.get("/").text

    assert client.post("/api/settings", json={"salary_ask_bump": "abc"}).status_code == 400
    assert client.post("/api/settings", json={"salary_ask_bump": 2_000_000}).status_code == 400
    # a bad bump must not change the floor sent in the same request
    assert client.post("/api/settings", json={"min_salary": 1, "salary_ask_bump": "x"}).status_code == 400
    assert client.get("/api/settings").json()["min_salary"] == floor

    r = client.post("/api/settings", json={"salary_ask_bump": "15k"}).json()
    assert r["ok"] and r["salary_ask_bump"] == 15_000 and "min_salary" not in r
    assert "salary_ask_bump: 15000" in path.read_text()
    assert client.get("/api/settings").json() == {"min_salary": floor, "salary_ask_bump": 15_000}
    kept = [l for l in path.read_text().splitlines() if l.lstrip().startswith("#")]
    assert kept[:len(comments)] == comments  # first save appends its own comment block

    r = client.post("/api/settings", json={"salary_ask_bump": 10000}).json()
    assert r["salary_ask_bump"] == 10_000 and r["previous_bump"] == 15_000
    assert path.read_text().count("salary_ask_bump:") == 1


def test_permanent_apply_failure_listed_and_retryable(client):
    """attempts=99 from the apply launcher (login_issue, captcha...) is a failed apply, not a filter drop."""
    db = sqlite3.connect(client.data / "applypilot.db")
    urls = [r[0] for r in db.execute("SELECT url FROM jobs WHERE applied_at IS NULL "
                                     "AND COALESCE(review_status, '') != 'rejected' LIMIT 2").fetchall()]
    if len(urls) < 2:
        pytest.skip("need two open jobs")
    failed, filtered = urls
    db.execute("UPDATE jobs SET apply_status='failed', apply_error='login_issue', apply_attempts=99 WHERE url=?",
               (failed,))
    db.execute("UPDATE jobs SET apply_status='failed', apply_error='low_wage: max $1 < $2', apply_attempts=99 "
               "WHERE url=?", (filtered,))
    db.commit()
    page = client.get("/q/failed", params={"text": "login_issue"}).text
    assert failed in page or failed.replace("&", "&amp;") in page
    assert filtered not in client.get("/q/failed").text
    assert client.get("/q/filtered", params={"text": "low_wage"}).status_code == 200
    r = client.post("/api/act", json={"urls": [filtered], "action": "retry_apply", "queue": "failed"}).json()
    assert r["done"] == 0                                  # filter drops are not retryable from here
    r = client.post("/api/act", json={"urls": [failed], "action": "retry_apply", "queue": "failed"}).json()
    assert r["done"] == 1
    assert db.execute("SELECT apply_status, apply_error, apply_attempts FROM jobs WHERE url=?",
                      (failed,)).fetchone() == (None, None, 0)


def test_needs_input_queue_and_answer(client):
    """Local patch #46: a parked job shows its questions; answering requeues it."""
    from applypilot import answers

    db = sqlite3.connect(client.data / "applypilot.db")
    db.row_factory = sqlite3.Row
    url = db.execute("SELECT url FROM jobs WHERE applied_at IS NULL "
                     "AND COALESCE(review_status, '') != 'rejected' LIMIT 1 OFFSET 2").fetchone()
    if not url:
        pytest.skip("need an open job")
    url = url[0]
    answers.record_questions(db, url, [{"question": "Notice period (months)", "type": "number"}])
    answers.park_job(db, url, 1)
    assert client.get("/api/counts").json()["counts"]["needs_input"] >= 1
    assert client.get("/q/needs_input").status_code == 200
    html = client.get("/job", params={"url": url, "queue": "needs_input"}).text
    assert "Notice period (months)" in html and 'class="answer-q open"' in html
    qid = answers.for_job(db, url)[0]["id"]
    assert client.post("/api/answer", json={"id": qid, "answer": " "}).status_code == 400
    r = client.post("/api/answer", json={"id": qid, "answer": "0.5", "scope": "job"}).json()
    assert r["ok"] and r["requeued"] == [url]
    assert db.execute("SELECT apply_status FROM jobs WHERE url=?", (url,)).fetchone()[0] is None
    page = client.get("/answers").text
    assert "Notice period (months)" in page and "this job" in page
    assert client.post("/api/answer/delete", json={"id": qid}).json()["ok"]
    assert client.post("/api/answer/delete", json={"id": qid}).status_code == 400


def test_answered_job_offers_apply_now(client):
    """Patch #49: once its last question is answered, the job panel offers Apply now."""
    from applypilot import answers

    db = sqlite3.connect(client.data / "applypilot.db")
    db.row_factory = sqlite3.Row
    url = db.execute("SELECT url FROM jobs WHERE applied_at IS NULL AND tailored_resume_path IS NOT NULL "
                     "AND COALESCE(review_status, '') != 'rejected' LIMIT 1").fetchone()
    if not url:
        pytest.skip("need an open tailored job")
    url = url[0]
    db.execute("UPDATE jobs SET send_status = 'approved' WHERE url = ?", (url,))
    db.commit()
    answers.record_questions(db, url, [{"question": "Earliest start date"}])
    answers.park_job(db, url, 1)
    html = client.get("/job", params={"url": url, "queue": "needs_input"}).text
    assert "apply-now-btn" not in html and 'class="answer-q open"' in html
    qid = next(q["id"] for q in answers.for_job(db, url) if q["status"] == "open")
    assert client.post("/api/answer", json={"id": qid, "answer": "two weeks", "scope": "job"}).json()["requeued"] == [url]
    html = client.get("/job", params={"url": url, "queue": "needs_input"}).text
    assert "apply-now-btn" in html and "All questions answered" in html
    db.execute("UPDATE jobs SET send_status = NULL WHERE url = ?", (url,))
    db.commit()
    from applypilot import review
    if review.send_required():
        assert "apply-now-btn" not in client.get("/job", params={"url": url}).text
    answers.delete(db, qid)


def test_role_gate_unfiltered_view_and_release(client):
    """Held titles leave 'Waiting for scoring'; the unfiltered view lists them and Send to scoring releases one."""
    c0 = client.get("/api/counts").json()
    assert c0["held_score"] > 0, "gate should hold sales/director/VP/manager/PM titles in the copied data"
    db = sqlite3.connect(client.data / "applypilot.db")
    url, title = db.execute("SELECT url, title FROM jobs WHERE score_hold IS NOT NULL AND score_hold != 'released' "
                            "AND full_description IS NOT NULL AND fit_score IS NULL "
                            "AND COALESCE(review_status, '') != 'rejected' LIMIT 1").fetchone()
    assert url not in client.get("/q/score").text
    page = client.get("/q/score", params={"view": "all"}).text
    assert url in page and "Send to scoring" in page and "held:" in page
    r = client.post("/api/act", json={"urls": [url], "action": "release", "queue": "score"}).json()
    assert r["done"] == 1
    assert db.execute("SELECT score_hold FROM jobs WHERE url=?", (url,)).fetchone()[0] == "released"
    c1 = client.get("/api/counts").json()
    assert c1["counts"]["score"] == c0["counts"]["score"] + 1 and c1["held_score"] == c0["held_score"] - 1
    assert client.post("/api/act", json={"urls": [url], "action": "release", "queue": "score"}).json()["errors"]
    assert client.post("/api/act", json={"urls": [url], "action": "hold", "queue": "score"}).json()["done"] == 1
    assert client.get("/api/counts").json()["counts"]["score"] == c0["counts"]["score"]
