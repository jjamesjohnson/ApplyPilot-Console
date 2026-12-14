"""ApplyPilot operations as plain functions that return JSON-safe dicts.

Every function here is called by ``python -m applypilot_runner <command> '<json args>'`` inside the
Python environment that has the (locally patched) ApplyPilot installed. ApplyPilot reads APPLYPILOT_DIR
when ``applypilot.config`` is first imported, so all ApplyPilot imports are done inside the functions,
after __main__ has set the environment.

Nothing here prompts, opens a browser window or waits for a keypress: these run unattended on a server.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

VALID_STAGES = ("discover", "enrich", "score", "tailor", "cover", "pdf")
LLM_STAGES = {"score", "tailor", "cover"}
VALIDATION_MODES = ("strict", "normal", "lenient")
MAX_APPLY_LIMIT = 50


class CommandError(Exception):
    """A problem the caller can fix (bad argument, missing setup). Reported without a traceback."""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _bootstrap():
    """Same setup as ApplyPilot's CLI: load .env, create folders, open/upgrade the database."""
    from applypilot.config import ensure_dirs, load_env
    from applypilot.database import init_db

    load_env()
    ensure_dirs()
    init_db()


def _app_dir() -> Path:
    from applypilot import config

    return config.APP_DIR


@contextmanager
def _exclusive(name: str = "run"):
    """One long ApplyPilot job at a time per data folder (Chrome uses fixed debug ports, SQLite one writer)."""
    lock_path = _app_dir() / f".runner-{name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CommandError(
                f"another ApplyPilot job is already running on this data folder ({lock_path}). "
                "Wait for it to finish, or check the console's Runs page for a stuck run."
            ) from None
        fh.write(str(os.getpid()))
        fh.flush()
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _conn():
    from applypilot.database import get_connection

    return get_connection()


def _stats() -> dict:
    from applypilot.database import get_stats

    return get_stats()


def _missing_for_tier(required: int) -> list[str]:
    """What is missing for ApplyPilot tier 2 (an LLM: HTTP key or Claude Code CLI) or 3 (auto-apply: Claude Code CLI + Chrome), in plain words."""
    import shutil

    from applypilot.config import get_chrome_path

    missing = []
    # patch #52: tier 3 here is auto-apply, which runs only through the Claude Code CLI + Chrome and
    # never calls the HTTP LLM, so a missing GEMINI/OPENAI/LLM_URL key must not block it.
    # patch #55: scoring/enrichment fall back to the Claude Code CLI when no HTTP key is set, so a
    # logged-in `claude` is enough. Older ApplyPilot installs without llm_available() keep the key check.
    try:
        from applypilot.llm import llm_available
    except ImportError:
        def llm_available() -> bool:
            return any(os.environ.get(k) for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL"))
    if required < 3 and not llm_available():
        missing.append("LLM settings: log in to the Claude Code CLI ('claude'), or set LLM_URL/LLM_API_KEY "
                       "(or GEMINI_API_KEY/OPENAI_API_KEY) in <APPLYPILOT_DIR>/.env")
    # local patch #44: tailor / judge / cover run through the Claude Code CLI by default.
    from applypilot.llm import cli_stages
    via_cli = cli_stages()
    if via_cli and required < 3 and not shutil.which(os.environ.get("CLAUDE_CLI_BIN", "claude")):
        missing.append(f"Claude Code CLI ('claude') is not on PATH; {', '.join(via_cli)} use it "
                       "(set LLM_BACKEND_<STAGE>=api in <APPLYPILOT_DIR>/.env to use the HTTP provider instead)")
    if required >= 3:
        if not shutil.which("claude"):
            missing.append("Claude Code CLI ('claude') is not on PATH")
        try:
            get_chrome_path()
        except FileNotFoundError:
            missing.append("Chrome/Chromium not found: install it or set CHROME_PATH")
    return missing


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def pipeline(stages: list[str] | None = None, min_score: int = 7, workers: int = 1,
             validation: str = "normal", dry_run: bool = False, dashboard: bool = True) -> dict:
    """Discover, enrich, score, tailor, cover, pdf (any subset). Does not apply."""
    stages = stages or ["all"]
    bad = [s for s in stages if s != "all" and s not in VALID_STAGES]
    if bad:
        raise CommandError(f"unknown stage(s) {bad}; valid: {', '.join(VALID_STAGES)}, all")
    if validation not in VALIDATION_MODES:
        raise CommandError(f"validation must be one of {', '.join(VALIDATION_MODES)}")
    if workers < 1:
        raise CommandError("workers must be at least 1")

    _bootstrap()
    # The CLI checks this before LLM stages; calling run_pipeline directly would skip it.
    if "all" in stages or LLM_STAGES & set(stages):
        missing = _missing_for_tier(2)
        if missing:
            raise CommandError("AI scoring/tailoring cannot run: " + "; ".join(missing))

    from applypilot.pipeline import run_pipeline

    with _exclusive():
        result = run_pipeline(stages=stages, min_score=min_score, dry_run=dry_run,
                              workers=workers, validation_mode=validation)
        out = {"ok": not result.get("errors"), **result, "stats": _stats()}
        if dashboard and not dry_run:
            out["dashboard_path"] = _write_dashboard()
    return out


def workday(boards: int | None = None, sites: list[str] | None = None) -> dict:
    """Search the next Workday sites in the rotation (your local patch), or exactly `sites`."""
    _bootstrap()
    from applypilot.discovery.workday import run_workday_discovery

    with _exclusive():
        r = run_workday_discovery(boards=boards, only=sites or None)
    return {"ok": not r.get("errors"), **r}


def apply(limit: int = 1, min_score: int = 7, model: str = "haiku", dry_run: bool = True,
          headless: bool = True, workers: int = 1, url: str | None = None) -> dict:
    """Run auto-apply for at most `limit` jobs. dry_run=True fills forms but never clicks Submit."""
    # launcher.main treats limit=0 as "run forever"; a scheduled job must always end.
    if not 1 <= limit <= MAX_APPLY_LIMIT:
        raise CommandError(f"limit must be between 1 and {MAX_APPLY_LIMIT}")
    if workers < 1 or workers > limit:
        raise CommandError("workers must be between 1 and limit")

    _bootstrap()
    from applypilot.config import PROFILE_PATH

    missing = _missing_for_tier(3)
    if missing:
        raise CommandError("auto-apply cannot run: " + "; ".join(missing))
    if not PROFILE_PATH.exists():
        raise CommandError(f"profile not found at {PROFILE_PATH}; copy profile.json into the data folder")
    conn = _conn()
    ready = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE tailored_resume_path IS NOT NULL AND applied_at IS NULL"
    ).fetchone()[0]
    if ready == 0:
        raise CommandError("no tailored resumes are ready; run the pipeline (score, tailor) first")

    cols = "url, title, site, apply_status, apply_error, apply_attempts, applied_at"
    before = {r["url"]: dict(r) for r in conn.execute(f"SELECT {cols} FROM jobs")}

    from applypilot.apply.launcher import main as apply_main

    started = datetime.now(timezone.utc).isoformat()

    with _exclusive():
        apply_main(limit=limit, target_url=url or None, min_score=min_score, headless=headless,
                   model=model, dry_run=dry_run, continuous=False, workers=workers)

    changed = []
    for r in _conn().execute(f"SELECT {cols} FROM jobs"):
        r = dict(r)
        if before.get(r["url"]) != r:
            changed.append({"title": r["title"], "site": r["site"], "status": r["apply_status"],
                            "error": r["apply_error"], "url": r["url"]})
    # patch #48: a dry run leaves the job row alone (it stays in Approved to send), so list the jobs it
    # checked from the dry_run_ok events instead.
    conn = _conn()
    has_events = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'job_events'").fetchone()
    checked = [] if not has_events else [dict(r) for r in conn.execute(
        "SELECT j.title, j.site, j.url FROM job_events e JOIN jobs j ON j.url = e.url "
        "WHERE e.action = 'dry_run_ok' AND e.at >= ? ORDER BY e.at", (started,))]
    seen = {c["url"] for c in changed}
    changed += [{**c, "status": "dry_run_ok", "error": None} for c in checked if c["url"] not in seen]
    # patch #51: a Claude account problem (credit, key, login) stops the run and puts the job back
    # untouched, so it shows only as an account_error event.
    account = [] if not has_events else [dict(r) for r in conn.execute(
        "SELECT j.title, j.site, j.url, e.reason FROM job_events e JOIN jobs j ON j.url = e.url "
        "WHERE e.action = 'account_error' AND e.at >= ? ORDER BY e.at", (started,))]
    seen = {c["url"] for c in changed}
    changed += [{"title": a["title"], "site": a["site"], "url": a["url"], "status": "account_error",
                 "error": a["reason"]} for a in account if a["url"] not in seen]
    applied = sum(1 for c in changed if c["status"] == "applied")
    out_error = {}
    if account:
        out_error = {"error": f"Claude account problem: {account[-1]['reason'].replace('_', ' ')}. "
                              "The job was put back in the queue without using an attempt."}
    return {
        "ok": not account,
        **out_error,
        "dry_run": dry_run,
        "applied": applied,
        "dry_run_ok": len(checked),
        "other": len(changed) - applied,
        "jobs": changed,
        "ready_before": ready,
        "logs": str(_app_dir() / "logs"),
    }


def status(min_score: int = 7, recent: int = 10) -> dict:
    """Counts per stage, the review queue, and the latest apply attempts."""
    _bootstrap()
    from applypilot import review

    conn = _conn()
    rows = conn.execute(
        "SELECT title, site, apply_status AS status, apply_error AS error, "
        "COALESCE(applied_at, last_attempted_at) AS at, url FROM jobs "
        "WHERE apply_status IS NOT NULL ORDER BY at DESC LIMIT ?", (recent,)
    ).fetchall()
    return {
        "ok": True,
        "data_dir": str(_app_dir()),
        "stats": _stats(),
        "approval_required": review.required(),
        "review": review.counts(conn, min_score),
        "recent_apply": [dict(r) for r in rows],
    }


def review_list(min_score: int = 7, limit: int = 25, redo: bool = False) -> dict:
    """Jobs waiting for approve/reject (replaces the keypress `applypilot review` on a server)."""
    _bootstrap()
    from applypilot import review

    jobs = review.queue(_conn(), min_score=min_score, redo=redo, limit=limit)
    keep = ("url", "title", "site", "location", "salary", "fit_score", "application_url", "review_status")
    out = []
    for j in jobs:
        item = {k: j.get(k) for k in keep}
        item["tailored"] = bool(j.get("tailored_resume_path"))
        item["reason"] = (j.get("score_reasoning") or "").strip()[:400]
        out.append(item)
    return {"ok": True, "approval_required": review.required(), "count": len(out), "jobs": out}


def review_decide(decisions: list[dict]) -> dict:
    """decisions: [{"url": ..., "decision": "approve" | "reject" | "clear"}, ...]"""
    mapping = {"approve": "approved", "reject": "rejected", "clear": None}
    for d in decisions:
        if not isinstance(d, dict) or not d.get("url") or d.get("decision") not in mapping:
            raise CommandError('each decision needs "url" and "decision" (approve, reject or clear)')

    _bootstrap()
    from applypilot import review

    conn = _conn()
    done, not_found = {"approve": 0, "reject": 0, "clear": 0}, []
    for d in decisions:
        if not conn.execute("SELECT 1 FROM jobs WHERE url = ?", (d["url"],)).fetchone():
            not_found.append(d["url"])
            continue
        review.set_status(conn, d["url"], mapping[d["decision"]])
        done[d["decision"]] += 1
    out = {"ok": not not_found, **done, "not_found": not_found, "review": review.counts(conn)}
    if not_found:
        out["error"] = f"{len(not_found)} url(s) not in the database (the others were saved): {not_found}"
    return out


def _write_dashboard(output_path: str | None = None) -> str:
    from applypilot.view import generate_dashboard

    return str(generate_dashboard(output_path))


def dashboard(output_path: str | None = None, inline: bool = False) -> dict:
    """Write ApplyPilot's static HTML dashboard. inline=True also returns the HTML."""
    _bootstrap()
    path = _write_dashboard(output_path)
    out = {"ok": True, "path": path, "bytes": Path(path).stat().st_size}
    if inline:
        out["html"] = Path(path).read_text(encoding="utf-8")
    return out


def mark(url: str, status: str, reason: str | None = None) -> dict:
    """Record a job you handled yourself: status 'applied' or 'failed'."""
    if status not in ("applied", "failed"):
        raise CommandError("status must be 'applied' or 'failed'")
    _bootstrap()
    if not _conn().execute("SELECT 1 FROM jobs WHERE url = ?", (url,)).fetchone():
        raise CommandError(f"no job with url {url}")
    from applypilot.apply.launcher import mark_job

    mark_job(url, status, reason=reason)
    return {"ok": True, "url": url, "status": status}


# apply_error prefixes that are decisions, not breakdowns: your title/wage filters (local patches) and the
# agent judging the job not a fit. ApplyPilot's stock reset_failed() would requeue these too.
DECISION_ERRORS = ("low_wage", "excluded_title", "not_a_fit")


def reset_failed(include_decisions: bool = False) -> dict:
    """Put failed jobs back in the apply queue.

    Same rows as ApplyPilot's reset_failed (any status except applied / in_progress), but by default
    jobs rejected by your filters or judged not a fit stay rejected; include_decisions=True resets them too.
    """
    _bootstrap()
    conn = _conn()
    where = ("(apply_status = 'failed' OR (apply_status IS NOT NULL "
             "AND apply_status NOT IN ('applied', 'in_progress')))")
    params: list = []
    if not include_decisions:
        for prefix in DECISION_ERRORS:
            where += " AND COALESCE(apply_error, '') NOT LIKE ?"
            params.append(prefix + "%")
    kept = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE apply_status = 'failed' AND ("
        + " OR ".join("apply_error LIKE ?" for _ in DECISION_ERRORS) + ")",
        [p + "%" for p in DECISION_ERRORS],
    ).fetchone()[0] if not include_decisions else 0
    cur = conn.execute(
        "UPDATE jobs SET apply_status = NULL, apply_error = NULL, apply_attempts = 0, agent_id = NULL "
        f"WHERE {where}", params)
    conn.commit()
    return {"ok": True, "reset": cur.rowcount, "kept_decisions": kept}


def migrate_paths(old_prefix: str, write: bool = False) -> dict:
    """Rewrite file paths stored in the database after moving the data folder to another machine.

    old_prefix is the data folder on the old machine, e.g. /Users/you/.applypilot. Paths starting with
    it are pointed at the current APPLYPILOT_DIR. write=False only reports what would change.
    """
    old = old_prefix.rstrip("/")
    if not old:
        raise CommandError("old_prefix is required")
    _bootstrap()
    new = str(_app_dir()).rstrip("/")
    conn = _conn()
    report = {"ok": True, "old_prefix": old, "new_prefix": new, "write": write, "columns": {}, "missing_files": []}
    for col in ("tailored_resume_path", "cover_letter_path"):
        rows = conn.execute(f"SELECT url, {col} FROM jobs WHERE {col} LIKE ?", (old + "/%",)).fetchall()
        report["columns"][col] = len(rows)
        for r in rows:
            moved = new + r[col][len(old):]
            if not Path(moved).exists():
                report["missing_files"].append(moved)
            if write:
                conn.execute(f"UPDATE jobs SET {col} = ? WHERE url = ?", (moved, r["url"]))
    if write:
        conn.commit()
    return report


def backup(keep: int = 14) -> dict:
    """Consistent copy of applypilot.db into <data>/backups/ (safe while other jobs run); keeps the newest `keep`."""
    import sqlite3
    from datetime import datetime

    if keep < 1:
        raise CommandError("keep must be at least 1")
    _bootstrap()
    from applypilot.config import DB_PATH

    folder = _app_dir() / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"applypilot.db.{datetime.now().strftime('%Y%m%d_%H%M%S')}_runner"
    src = sqlite3.connect(DB_PATH)
    try:
        with sqlite3.connect(dest) as out:
            src.backup(out)
    finally:
        src.close()
    ours = sorted([*folder.glob("applypilot.db.*_runner"), *folder.glob("applypilot.db.*_windmill")],  # _windmill: older name
                  key=lambda p: p.name.rsplit("_", 1)[0])
    removed = [p.name for p in ours[:-keep]]
    for p in ours[:-keep]:
        p.unlink()
    return {"ok": True, "path": str(dest), "bytes": dest.stat().st_size, "removed": removed}


COMMANDS = {
    "backup": backup,
    "pipeline": pipeline,
    "workday": workday,
    "apply": apply,
    "status": status,
    "review_list": review_list,
    "review_decide": review_decide,
    "dashboard": dashboard,
    "mark": mark,
    "reset_failed": reset_failed,
    "migrate_paths": migrate_paths,
}
