"""Phase queues: which jobs sit between which phases, and what you can do with them there.

Every queue is a WHERE clause over ``jobs``. The clauses mirror the selection queries the
ApplyPilot phases themselves use (see review.py / database.get_jobs_by_stage), so "N waiting for
enrichment" here is what ``run enrich`` will actually pick up.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from pathlib import Path

NOT_REJ = "COALESCE(review_status, '') != 'rejected'"
# title / salary filters mark a job apply_status='failed', apply_attempts=99 with a tagged apply_error.
# The apply launcher ALSO writes attempts=99 for "permanent" agent failures (login_issue, captcha, expired,
# ...), so attempts alone cannot tell a filtered job from a failed apply: the error tag does.
FILTER_ERR = "(COALESCE(apply_error, '') LIKE 'low_wage:%' OR COALESCE(apply_error, '') LIKE 'excluded_title:%')"
FILTERED = f"COALESCE(apply_attempts, 0) >= 99 AND applied_at IS NULL AND {FILTER_ERR}"
NOT_FILTERED = "COALESCE(apply_attempts, 0) < 99"
APPLY_FAILED = f"apply_status IN ('failed', 'manual') AND applied_at IS NULL AND NOT {FILTER_ERR}"
# local patch #58: role gate (applypilot.score_gate) holds some titles back from scoring
NOT_HELD = "(score_hold IS NULL OR score_hold = 'released')"
HELD = "score_hold IS NOT NULL AND score_hold != 'released'"
OPEN = "applied_at IS NULL AND COALESCE(apply_status, '') NOT IN ('applied', 'in_progress')"


@dataclass
class Queue:
    key: str
    title: str
    where: str
    blurb: str
    reject_stage: str | None = None
    actions: list[str] = field(default_factory=list)
    order: str = "fit_score DESC NULLS LAST, discovered_at DESC"
    runs: list[str] = field(default_factory=list)  # run kinds that consume this queue
    group: str = "flow"  # flow | side
    all_where: str | None = None  # unfiltered view (?view=all); None = the queue has no filter to lift


def _skip_sites() -> str:
    """Sites enrichment never visits (detail.SKIP_DETAIL_SITES); importing it is cheap (playwright is lazy)."""
    try:
        from applypilot.enrichment.detail import SKIP_DETAIL_SITES
    except Exception:  # pragma: no cover - fall back to the 0.3.0 list
        SKIP_DETAIL_SITES = {"glassdoor", "google", "Workopolis"}
    return ", ".join("'" + s.replace("'", "''") + "'" for s in sorted(SKIP_DETAIL_SITES))


def queues(min_score: int, review_gate: bool, send_gate: bool) -> dict[str, Queue]:
    approved = "review_status = 'approved'" if review_gate else NOT_REJ
    skip = _skip_sites()
    qs = [
        Queue("enrich", "Waiting for enrichment",
              f"detail_scraped_at IS NULL AND site NOT IN ({skip}) AND {NOT_REJ}",
              "Discovered jobs. Enrichment fetches the full description and the apply link.",
              reject_stage="discover", actions=["reject"], order="discovered_at DESC",
              runs=["discover", "workday", "enrich"]),
        Queue("score", "Waiting for scoring",
              f"full_description IS NOT NULL AND fit_score IS NULL AND {NOT_REJ} AND {NOT_HELD}",
              "Enriched jobs. Scoring asks the LLM for a 1-10 fit score (one call per job). Sales, pre-sales, "
              "director, VP, manager and project-manager titles are held back by the role gate: open the "
              "unfiltered view to see them and send one to scoring.",
              reject_stage="enrich", actions=["reject", "release", "hold"], order="discovered_at DESC",
              runs=["score"],
              all_where=f"full_description IS NOT NULL AND fit_score IS NULL AND {NOT_REJ}"),
        Queue("review", "Waiting for review",
              f"fit_score >= {int(min_score)} AND full_description IS NOT NULL AND {OPEN} AND {NOT_FILTERED} "
              "AND review_status IS NULL",
              f"Scored {min_score}+. Approve to let tailor / cover letter / apply use them"
              + ("" if review_gate else " (review gate is OFF in searches.yaml: undecided jobs also proceed)") + ".",
              reject_stage="review", actions=["approve", "reject"],
              order="(tailored_resume_path IS NULL), fit_score DESC, discovered_at DESC"),
        Queue("tailor", "Approved, waiting for tailoring",
              f"{approved} AND fit_score >= {int(min_score)} AND full_description IS NOT NULL "
              f"AND tailored_resume_path IS NULL AND {OPEN} AND {NOT_FILTERED}",
              "Tailor writes a resume per job (LLM). Jobs with 5 failed attempts are skipped by tailor.",
              reject_stage="tailor", actions=["reject", "clear"], runs=["tailor"]),
        Queue("send", "Waiting for send review",
              f"tailored_resume_path IS NOT NULL AND {approved} AND {OPEN} AND {NOT_FILTERED} "
              "AND send_status IS NULL",
              "Check the tailored resume and cover letter. Approve to send"
              + ("" if send_gate else " (send gate is OFF in searches.yaml: apply does not wait for this)") + ".",
              reject_stage="send", actions=["send_approve", "reject"], runs=["cover", "pdf"]),
        Queue("ready", "Approved to send",
              f"send_status = 'approved' AND {NOT_REJ} AND applied_at IS NULL AND apply_status IS NULL",
              "Apply takes jobs from here, highest score first.",
              reject_stage="apply", actions=["send_clear", "reject", "apply_now"], runs=["apply"]),
        Queue("failed", "Apply failed",
              f"{APPLY_FAILED} AND {NOT_REJ}",
              "Apply attempts that did not finish, including ones the agent marked permanent (login_issue, "
              "captcha, expired, ...). Retry puts them back in the apply queue. Search matches the error too.",
              reject_stage="apply", actions=["retry_apply", "mark_applied", "reject"],
              order="last_attempted_at DESC NULLS LAST"),
        Queue("needs_input", "Needs your answers",
              f"apply_status = 'needs_input' AND applied_at IS NULL AND {NOT_REJ}",
              "The apply agent stopped before submitting: these forms ask required questions the profile and "
              "saved answers do not cover. Answer them in the panel; a job goes back to Approved to send once "
              "all its questions are answered. Saved answers are reused for every later job.",
              reject_stage="apply", actions=["reject", "mark_applied"],
              order="last_attempted_at DESC NULLS LAST"),
        Queue("applied", "Applied", "applied_at IS NOT NULL", "Submitted applications.",
              order="applied_at DESC"),
        Queue("enrich_errors", "Enrichment errors",
              f"detail_scraped_at IS NOT NULL AND full_description IS NULL AND {NOT_REJ}",
              "Enrichment could not read these. Retry puts them back in the enrichment queue.",
              reject_stage="enrich", actions=["retry_enrich", "reject"], order="detail_scraped_at DESC",
              group="side"),
        Queue("unenrichable", "Not enrichable",
              f"detail_scraped_at IS NULL AND site IN ({skip}) AND full_description IS NULL AND {NOT_REJ}",
              "Enrichment skips these sites (SKIP_DETAIL_SITES) and discovery gave no description, so they "
              "can never be scored. Reject them, or open the posting and apply by hand.",
              reject_stage="discover", actions=["reject"], order="discovered_at DESC", group="side"),
        Queue("below", f"Scored below {min_score}",
              f"fit_score < {int(min_score)} AND fit_score > 0 AND {OPEN} AND {NOT_FILTERED} AND {NOT_REJ}",
              "Not used by tailor or apply. Reject to tidy up, or lower --min-score.",
              reject_stage="score", actions=["reject"], group="side"),
        Queue("filtered", "Filtered automatically",
              f"{FILTERED} AND {NOT_REJ}",
              "Dropped by exclude_titles / min_salary / clearance rules in searches.yaml.",
              reject_stage="score", actions=["reject"], order="discovered_at DESC", group="side"),
        Queue("rejected", "Rejected", "review_status = 'rejected'",
              "Rejected jobs are skipped by every phase. Clear or undo to bring one back.",
              actions=["reason", "clear", "undo"], order="reviewed_at DESC", group="side"),
    ]
    return {q.key: q for q in qs}


LIST_COLS = ("url, title, site, location, salary, salary_max, fit_score, discovered_at, application_url, "
             "apply_status, apply_error, apply_attempts, review_status, rejected_stage, reject_reason, "
             "send_status, tailored_resume_path, cover_letter_path, tailor_attempts, detail_error, "
             "last_attempted_at, applied_at, reviewed_at, score_hold")


def counts(conn, qs: dict[str, Queue]) -> dict[str, int]:
    return {k: conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {q.where}").fetchone()[0] for k, q in qs.items()}


def held_count(conn) -> int:
    """Jobs the role gate is holding back from scoring (enriched, unscored, not rejected)."""
    return conn.execute(f"SELECT COUNT(*) FROM jobs WHERE full_description IS NOT NULL AND fit_score IS NULL "
                        f"AND {NOT_REJ} AND {HELD}").fetchone()[0]


def list_jobs(conn, q: Queue, text: str = "", site: str = "", limit: int = 300, offset: int = 0,
              unfiltered: bool = False) -> tuple[list[dict], int, list[str]]:
    base = q.all_where if unfiltered and q.all_where else q.where
    where, params = base, []
    if text:
        where += " AND (title LIKE ? OR site LIKE ? OR location LIKE ? OR url LIKE ? OR apply_error LIKE ?)"
        params += [f"%{text}%"] * 5
    if site:
        where += " AND site = ?"
        params.append(site)
    total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}", params).fetchone()[0]
    rows = conn.execute(f"SELECT {LIST_COLS} FROM jobs WHERE {where} ORDER BY {q.order} LIMIT ? OFFSET ?",
                        params + [limit, offset]).fetchall()
    sites = [r[0] for r in conn.execute(
        f"SELECT site FROM jobs WHERE {base} GROUP BY site ORDER BY COUNT(*) DESC").fetchall() if r[0]]
    return [dict(r) for r in rows], total, sites


def _read(path: str | None, limit: int = 200_000) -> str | None:
    if not path:
        return None
    p = Path(path)
    if p.suffix == ".pdf":
        p = p.with_suffix(".txt")
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return None


def _clean_desc(text: str | None) -> str:
    text = text or ""
    return re.sub(r"[^{}\n]{1,80}\{[^{}]{0,300}\}", " ", text)  # stray CSS rules in some Indeed posts


def job_detail(conn, url: str, base_resume: Path) -> dict | None:
    row = conn.execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
    if row is None:
        return None
    job = dict(row)
    job["full_description"] = _clean_desc(job.get("full_description") or job.get("description"))
    job["events"] = [dict(r) for r in conn.execute(
        "SELECT action, stage, reason, source, at FROM job_events WHERE url = ? ORDER BY id DESC LIMIT 20",
        (url,)).fetchall()]
    resume = _read(job.get("tailored_resume_path"))
    job["resume_text"] = resume
    job["cover_text"] = _read(job.get("cover_letter_path"))
    job["resume_pdf"] = _pdf_for(job.get("tailored_resume_path"))
    job["cover_pdf"] = _pdf_for(job.get("cover_letter_path"))
    job["resume_diff"] = None
    if resume:
        try:
            base = base_resume.read_text(encoding="utf-8", errors="replace")
            job["resume_diff"] = _diff(base, resume)
        except OSError:
            pass
    from applypilot import answers  # local patch #46
    job["questions"] = answers.for_job(conn, url)
    reasoning = (job.get("score_reasoning") or "").strip().split("\n")
    job["matched"] = reasoning[0] if reasoning else ""
    job["why"] = " ".join(reasoning[1:]).strip()
    return job


def _pdf_for(path: str | None) -> str | None:
    if not path:
        return None
    pdf = Path(path).with_suffix(".pdf")
    return str(pdf) if pdf.exists() else None


def _diff(base: str, new: str) -> list[tuple[str, str]]:
    """Line diff as (kind, text) pairs, kind in {' ', '+', '-'}; unchanged runs collapsed."""
    out: list[tuple[str, str]] = []
    a, b = base.splitlines(), new.splitlines()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            n = i2 - i1
            if n > 4:
                out += [(" ", a[i1]), ("~", f"… {n - 2} unchanged lines …"), (" ", a[i2 - 1])]
            else:
                out += [(" ", line) for line in a[i1:i2]]
        else:
            out += [("-", line) for line in a[i1:i2]]
            out += [("+", line) for line in b[j1:j2]]
    return out
