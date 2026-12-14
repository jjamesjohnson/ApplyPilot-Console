"""FastAPI app: board, phase queues, job detail, decisions, runs.

Local only: bound to 127.0.0.1, requests must carry a localhost Host header (blocks DNS rebinding) and
every POST needs the per-process CSRF token that the pages embed (blocks other sites in your browser
from posting to the console).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from applypilot import answers, review, score_gate
from applypilot.config import APP_DIR, RESUME_PATH, ensure_dirs, load_env
from applypilot.database import get_connection, init_db

from applypilot_web import __version__
from applypilot_web.queues import APPLY_FAILED, held_count, job_detail, list_jobs, queues, counts
from applypilot_web.runs import RunManager
from applypilot_web import settings as user_settings

HERE = Path(__file__).parent
REPO = HERE.parent
CSRF = secrets.token_urlsafe(32)
SETTINGS = {"min_score": int(os.environ.get("APPLYPILOT_WEB_MIN_SCORE", "7")),
            "port": int(os.environ.get("APPLYPILOT_WEB_PORT", "8765"))}
RUN_PYTHON = os.environ.get("APPLYPILOT_PYTHON", sys.executable)

DECISIONS = {"approve", "reject", "clear", "send_approve", "send_clear", "reason"}
OTHER_ACTIONS = {"undo", "retry_enrich", "retry_apply", "mark_applied", "release", "hold"}
REJECT_REASONS = ["not a fit", "salary", "location", "clearance", "seniority", "company",
                  "applied elsewhere", "duplicate", "posting closed"]


def _reasons() -> list[str]:
    """Reasons used before (most used first), then the built-in presets."""
    try:
        return review.reason_suggestions(get_connection(), REJECT_REASONS)
    except Exception:
        return list(REJECT_REASONS)
RUN_KINDS = [  # (kind, label, blurb)
    ("discover", "Discover", "JobSpy + Workday + smart extract"),
    ("workday", "Workday only", "next Workday sites in the rotation"),
    ("enrich", "Enrich", "full descriptions + apply links"),
    ("score", "Score", "LLM fit score"),
    ("tailor", "Tailor", "LLM resume per approved job"),
    ("cover", "Cover letters", "LLM cover letter per tailored job"),
    ("pdf", "PDF", "render resumes + letters"),
    ("tailor_cover_pdf", "Tailor + cover + PDF", "all three, in order"),
    ("apply", "Apply", "Claude + Chrome, send-approved jobs"),
]

load_env()
ensure_dirs()
init_db()

app = FastAPI(title="ApplyPilot console", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
# scraped URLs end up in href attributes: only allow http(s)
templates.env.filters["href"] = lambda u: u if isinstance(u, str) and u.lower().startswith(
    ("http://", "https://")) else "#"
runs = RunManager(APP_DIR, RUN_PYTHON, REPO)


# Request log (patch #50): page loads, panel loads and every change request, with its status, so a
# Save that "does nothing" can be traced afterwards. <APPLYPILOT_DIR>/logs/web/console.log, ~1 MB kept.
REQUEST_LOG = APP_DIR / "logs" / "web" / "console.log"
_QUIET = ("/static/", "/api/counts", "/favicon.ico")


def _log_request(method: str, path: str, status: int, note: str = "") -> None:
    if path.startswith(_QUIET):
        return
    try:
        REQUEST_LOG.parent.mkdir(parents=True, exist_ok=True)
        if REQUEST_LOG.exists() and REQUEST_LOG.stat().st_size > 1_000_000:
            REQUEST_LOG.replace(REQUEST_LOG.with_suffix(".log.1"))
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with REQUEST_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{stamp} {method} {path} {status}{' ' + note if note else ''}\n")
    except OSError:
        pass


@app.middleware("http")
async def local_only(request: Request, call_next):
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
    path = request.url.path
    if host not in ("127.0.0.1", "localhost", "::1"):
        _log_request(request.method, path, 403, f"forbidden host {host!r}")
        return JSONResponse({"error": "forbidden host"}, status_code=403)
    if request.method not in ("GET", "HEAD") and not secrets.compare_digest(
            request.headers.get("x-csrf-token", ""), CSRF):
        _log_request(request.method, path, 403, "missing or wrong CSRF token (page older than this console?)")
        return JSONResponse({"error": "missing or wrong CSRF token; reload the page"}, status_code=403)
    try:
        response = await call_next(request)
    except Exception as e:
        _log_request(request.method, path, 500, f"{type(e).__name__}: {e}")
        raise
    _log_request(request.method, path, response.status_code)
    return response


@app.post("/api/client-log")
async def api_client_log(request: Request):
    """The page reports its own errors and failed saves here (patch #50), so they reach console.log."""
    try:
        body = await request.json()
    except ValueError:
        body = {}
    msg = " ".join(str(body.get("msg") or "").split())[:600]
    ua = (request.headers.get("user-agent") or "")[:120]
    _log_request("CLIENT", str(body.get("where") or "page")[:60], 0, f"{msg} | {ua}")
    return {"ok": True}


def _last_run() -> dict | None:
    """Newest run (the active one while a run is going), trimmed for the header bar."""
    last = runs.history(1)
    return {k: last[0][k] for k in ("id", "label", "status", "ended_at")} if last else None


def _sweep_gate(conn) -> None:
    """Bring the role gate up to date (new discoveries, edited patterns) before any count or list is read."""
    try:
        score_gate.sweep(conn)
    except Exception as e:  # never break a page over the gate
        _log_request("GATE", "sweep", 0, f"{type(e).__name__}: {e}")


def _ctx(request: Request, **kw) -> dict:
    conn = get_connection()
    _sweep_gate(conn)
    qs = _queues()
    return {"request": request, "held_score": held_count(conn), "csrf": CSRF, "version": __version__, "qs": qs, "counts": counts(conn, qs),
            "review_gate": review.required(), "send_gate": review.send_required(),
            "min_score": SETTINGS["min_score"], "min_salary": user_settings.get_min_salary(),
            "salary_ask_bump": user_settings.get_salary_ask_bump(),
            "active_run": runs.active_id(), "last_run": _last_run(),
            "data_dir": str(APP_DIR), **kw}


def _queues():
    return queues(SETTINGS["min_score"], review.required(), review.send_required())


# -- pages -------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def board(request: Request):
    return templates.TemplateResponse(request, "board.html", _ctx(
        request, run_kinds=RUN_KINDS, history=runs.history(8)))


@app.get("/q/{key}", response_class=HTMLResponse)
def queue_page(request: Request, key: str, text: str = "", site: str = "", offset: int = 0, view: str = ""):
    qs = _queues()
    if key not in qs:
        raise HTTPException(404, "no such queue")
    conn = get_connection()
    _sweep_gate(conn)
    unfiltered = view == "all" and qs[key].all_where is not None
    jobs, total, sites = list_jobs(conn, qs[key], text=text.strip(), site=site,
                                   offset=max(offset, 0), unfiltered=unfiltered)
    return templates.TemplateResponse(request, "queue.html", _ctx(
        request, q_key=key, q=qs[key], jobs=jobs, total=total, sites=sites, text=text, site=site, offset=offset,
        unfiltered=unfiltered,
        reasons=_reasons(), run_kinds=[r for r in RUN_KINDS if r[0] in qs[key].runs]))


@app.get("/job", response_class=HTMLResponse)
def job_partial(request: Request, url: str, queue: str = ""):
    job = job_detail(get_connection(), url, RESUME_PATH)
    if job is None:
        raise HTTPException(404, "job not found")
    qs = _queues()
    job["can_apply"], job["apply_block"] = _apply_readiness(job)
    return templates.TemplateResponse(request, "job.html", {
        "request": request, "job": job, "q": qs.get(queue), "reasons": _reasons()})


def _apply_readiness(job: dict) -> tuple[bool, str]:
    """Whether "Apply now" can send this one job (patch #49), else why not.

    Mirrors what the launcher's targeted acquire_job accepts, so the button only shows when a run
    would actually pick the job up: tailored, not applied, not rejected, not mid-run, no open agent
    questions, and send-approved when the send gate is on.
    """
    if job.get("applied_at"):
        return False, "already applied"
    if job.get("review_status") == "rejected":
        return False, "rejected"
    if not job.get("tailored_resume_path"):
        return False, "no tailored resume yet"
    if job.get("apply_status") == "in_progress":
        return False, "an apply run has this job now"
    if any(q.get("status") == answers.OPEN for q in job.get("questions") or []):
        return False, "answer the open questions first"
    if review.send_required() and job.get("send_status") != "approved":
        return False, "approve it to send first"
    return True, ""


@app.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request):
    return templates.TemplateResponse(request, "runs.html", _ctx(request, history=runs.history(200)))


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, run_id: int):
    rec = runs.get(run_id)
    if rec is None:
        raise HTTPException(404, "no such run")
    result = json.loads(rec["result_json"]) if rec.get("result_json") else None
    return templates.TemplateResponse(request, "run.html", _ctx(request, run=rec, result=result))


@app.get("/file")
def file(path: str):
    p = Path(path).resolve()
    if APP_DIR.resolve() not in p.parents or p.suffix not in (".pdf", ".txt", ".json") or not p.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(p)


@app.get("/answers", response_class=HTMLResponse)
def answers_page(request: Request):
    conn = get_connection()
    return templates.TemplateResponse(request, "answers.html", _ctx(request, saved=answers.bank(conn)))


# -- api ---------------------------------------------------------------------

@app.get("/api/reasons")
def api_reasons():
    return {"reasons": _reasons()}


@app.get("/api/counts")
def api_counts():
    conn = get_connection()
    _sweep_gate(conn)
    return {"counts": counts(conn, _queues()), "held_score": held_count(conn), "active_run": runs.active_id(), "last_run": _last_run()}


@app.post("/api/answer")
async def api_answer(request: Request):
    """Answer / re-answer one question: {id, answer, scope: 'global'|'job'} (local patch #46)."""
    body = await request.json()

    def run() -> dict:
        conn = get_connection()
        try:
            return {"ok": True, **answers.answer(conn, int(body.get("id")), str(body.get("answer") or ""),
                                                 str(body.get("scope") or "global"))}
        except (KeyError, TypeError, ValueError) as e:
            if conn.in_transaction:
                conn.rollback()
            msg = "no such question" if isinstance(e, KeyError) else str(e) or "bad request"
            return {"ok": False, "error": msg}
    r = await asyncio.to_thread(run)
    return r if r["ok"] else JSONResponse(r, status_code=400)


@app.post("/api/answer/delete")
async def api_answer_delete(request: Request):
    body = await request.json()

    def run() -> dict:
        conn = get_connection()
        try:
            answers.delete(conn, int(body.get("id")))
            return {"ok": True}
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "no such question"}
    r = await asyncio.to_thread(run)
    return r if r["ok"] else JSONResponse(r, status_code=400)


@app.post("/api/act")
async def api_act(request: Request):
    body = await request.json()
    urls, action = body.get("urls") or [], body.get("action")
    reason = review.clean_reason(body.get("reason"))
    q = _queues().get(body.get("queue") or "")
    if action not in DECISIONS | OTHER_ACTIONS or not isinstance(urls, list) or not urls:
        raise HTTPException(400, "need urls[] and a known action")
    return await asyncio.to_thread(_act, urls, action, reason, q)


def _act(urls: list[str], action: str, reason: str | None, q) -> dict:
    conn = get_connection()
    done, errors = 0, []
    for url in urls:
        try:
            if action in DECISIONS:
                stage = (q.reject_stage if q else None) if action == "reject" else None
                review.decide(conn, url, action, stage=stage,
                              reason=reason if action in ("reject", "reason") else None, source="web")
            elif action == "undo":
                if review.undo(conn, url, source="web") is None:
                    raise ValueError("nothing to undo")
            elif action == "release":
                score_gate.release(conn, url, source="web")
            elif action == "hold":
                score_gate.hold(conn, url, source="web")
            elif action == "retry_enrich":
                conn.execute("UPDATE jobs SET detail_scraped_at = NULL, detail_error = NULL WHERE url = ?",
                             (url,))
                review.log_event(conn, url, "retry_enrich", stage="enrich", source="web")
            elif action == "retry_apply":
                cur = conn.execute(
                    "UPDATE jobs SET apply_status = NULL, apply_error = NULL, apply_attempts = 0 "
                    f"WHERE url = ? AND {APPLY_FAILED}", (url,))
                if cur.rowcount == 0:
                    raise ValueError("not a retryable failed apply")
                review.log_event(conn, url, "retry_apply", stage="apply", source="web")
            elif action == "mark_applied":
                from applypilot.apply.launcher import mark_job
                mark_job(url, "applied")
                review.log_event(conn, url, "mark_applied", stage="apply", source="web")
            done += 1
        except KeyError:
            errors.append(f"{url}: not in the database")
        except ValueError as e:
            errors.append(f"{url}: {e}")
        finally:
            # a raised error must not leave the implicit UPDATE transaction open (it locks the DB
            # for every other connection); successful actions have already committed via log_event/decide
            if conn.in_transaction:
                conn.commit()
    return {"ok": not errors, "done": done, "errors": errors}


@app.get("/api/settings")
def api_settings():
    return {"min_salary": user_settings.get_min_salary(),
            "salary_ask_bump": user_settings.get_salary_ask_bump()}


@app.post("/api/settings")
async def api_save_settings(request: Request):
    body = await request.json()
    if not isinstance(body, dict) or not ({"min_salary", "salary_ask_bump"} & body.keys()):
        raise HTTPException(400, "need min_salary or salary_ask_bump")

    def save() -> dict:
        out: dict = {}
        if "salary_ask_bump" in body:  # patch #45; validate before touching the floor
            user_settings.parse_min_salary(body["salary_ask_bump"], "salary_ask_bump", user_settings.MAX_BUMP)
        if "min_salary" in body:
            out.update(user_settings.set_min_salary(body["min_salary"], get_connection()))
        if "salary_ask_bump" in body:
            out.update(user_settings.set_salary_ask_bump(body["salary_ask_bump"]))
        return out
    try:
        return {"ok": True, **await asyncio.to_thread(save)}
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except RuntimeError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)


@app.post("/api/runs")
async def api_start_run(request: Request):
    body = await request.json()
    try:
        run_id = runs.start(body.get("kind", ""), body.get("opts") or {})
    except (ValueError, RuntimeError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    return {"ok": True, "id": run_id}


@app.post("/api/runs/{run_id}/cancel")
def api_cancel(run_id: int):
    return {"ok": runs.cancel(run_id)}


@app.get("/api/runs/{run_id}/stream")
async def api_stream(run_id: int, request: Request):
    if runs.get(run_id) is None:
        raise HTTPException(404, "no such run")

    async def gen():
        pos = 0
        while True:
            lines, finished = runs.lines_since(run_id, pos)
            for line in lines:
                yield f"data: {json.dumps(line)}\n\n"
            pos += len(lines)
            if finished:
                rec = runs.get(run_id) or {}
                yield f"event: done\ndata: {json.dumps({'status': rec.get('status')})}\n\n"
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("/static/favicon.svg")
