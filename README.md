# ApplyPilot-Console

A local web console and a subprocess runner for **ApplyPilot**, using the patched fork at
[jjamesjohnson/ApplyPilot](https://github.com/jjamesjohnson/ApplyPilot) (branch `local`; the patch list is
its `PATCHES.md`). Everything runs on your own machine. Your data (profile, resumes, `.env`, the job database,
logs) stays in `~/.applypilot` (`APPLYPILOT_DIR`) and is never part of this repo.

| Path | What |
|---|---|
| `applypilot_web/` | **Web console** (FastAPI, no JS build). Runs each phase, shows the live log, and lets you approve / reject jobs between phases. See below. |
| `applypilot_runner/` | Runner: `python -m applypilot_runner <command> '<json>'`. It calls ApplyPilot functions and prints one JSON result line. Commands: `pipeline`, `workday`, `apply`, `status`, `review_list`, `review_decide`, `dashboard`, `mark`, `reset_failed`, `migrate_paths`, `backup`. |
| `bin/applypilot-web` | Starts the console (creates `.venv` on first use, constrained by `requirements.lock`). |
| `tests/test_web.py` | Offline pytest for the console, against a copy of the data folder. |
| `tests/test_process_safety_web.py` | Cancel on an apply run stops it (patch #47). |
| `tests/smoke.sh` | Offline runner checks against a copy of a data folder. Never starts Chrome or Claude. |

Why phases run in a subprocess: ApplyPilot installs signal handlers, starts Chrome and draws a live terminal
display. Keeping that in its own process group means a run can be cancelled without touching the server.

## Install

```bash
git clone https://github.com/jjamesjohnson/ApplyPilot.git ~/projects/ApplyPilot
git -C ~/projects/ApplyPilot switch local
~/.pyenv/versions/3.13.0/bin/python -m pip install --no-deps -e ~/projects/ApplyPilot   # the `applypilot` CLI + runner
bin/applypilot-web            # first start creates .venv; install the fork into it too:
.venv/bin/python -m pip install --no-deps -e ~/projects/ApplyPilot
```

## Web console (run on the Mac)

```bash
bin/applypilot-web                                  # http://127.0.0.1:8765/ opens in the browser
bin/applypilot-web --port 8800 --min-score 8 --no-open
```

The pipeline and where you can step in:

```
discover → enrich → score → [REVIEW: approve/reject] → tailor → cover → pdf → [SEND: approve/reject] → apply
   └─ reject ─┴─ reject ─┘
```

- **Reject at any phase.** A rejected job is skipped by every later phase, whatever the gates say
  (enrich, score, tailor, cover and apply all check it). Pick a reason; it is stored with the phase.
- **Review gate** (`require_approval: true` in `searches.yaml`): tailor, cover and apply only use approved jobs.
- **Send gate** (`require_send_approval: true`): apply only uses jobs you approved after reading the
  tailored resume (shown as a diff against your base resume) and the cover letter.
- **Undo**: every decision is logged in the `job_events` table with the previous values; `u` (or the
  Undo button) walks back one decision at a time.
- **Runs**: one at a time, as a subprocess (`python -m applypilot_runner …`) with a live log.
  Cancel sends SIGINT, then SIGTERM after 20 s. History is in `<data>/web.db`, logs are in `<data>/logs/web/`.
  tailor and cover check each job again right before the LLM call, so rejecting during a run saves tokens.
- **Header bar** on every page: queue counts plus the run indicator (`● run #N running`, then
  `last run #N ok|error|cancelled`). It polls every 2 s during a run and every 10 s when idle. When a run ends,
  every open tab updates its counts and shows a toast; the board and Runs page also reload their run table.
- **Layout**: the window never scrolls. The header, flow buttons (▶ Score etc.) and queue action bar stay
  in place, and the job list, job detail, live log and run table each scroll on their own. In windows
  shorter than 560 px or narrower than 860 px, the page falls back to normal scrolling.
- **Wage floor**: the board's *Filters* panel edits `min_salary` (annual USD, 0 = off; `100k` and
  `$100,000` also work) and the header shows the current value. Saving rewrites only the `min_salary:` line
  in `~/.applypilot/searches.yaml` (comments kept) and re-checks stored jobs right away: jobs whose posted pay
  tops out below the new floor are dropped as `low_wage`, and lowering it restores jobs it dropped before.
  API: `GET/POST /api/settings` `{"min_salary": N}`.
- **Salary ask** (patch #45): what the apply agent enters for desired salary. A posted range gives
  halfway between the wage floor and the top of the range ($100K floor, $110K–$170K posted → $135K). No posted
  pay gives floor + `salary_ask_bump` (default $10,000, editable next to the wage floor; saved as
  `salary_ask_bump:` in searches.yaml). API: `POST /api/settings` `{"salary_ask_bump": N}`.
- **Needs your answers** (patch #46): when a form has a REQUIRED question that the profile, salary rules
  and saved answers do not cover (notice period, current total comp, travel %, ...), the apply agent does not
  guess. It stops before Submit with `RESULT:NEEDS_INPUT` plus a JSON list of the questions; the job is parked
  as `apply_status = 'needs_input'` (no apply attempt counted) and the questions show in the job panel.
  Answer each one (for **all jobs**, the default, or **this job** only). A global answer also closes the same
  question on other parked jobs. When a job has nothing left open it goes back to *Approved to send*, and every
  later apply prompt lists the saved answers. *Saved answers* (header link, `/answers`) edits or deletes them.
  Stored in the `answers` table of `applypilot.db`. API: `POST /api/answer` `{id, answer, scope}`,
  `POST /api/answer/delete` `{id}`.
- **Apply** defaults to a dry run (fills the forms, never clicks Submit) with a visible Chrome window.
  A dry run never marks a job applied: the job stays in *Approved to send*, and the run result lists each
  job it checked with status `dry_run_ok` (read from `job_events`; patch #48).
- **Cancel** on an apply run stops it: one SIGINT skips the current job, a second (2 s later) stops the run,
  then SIGTERM/SIGKILL if it is still going (patch #47). Running pytest or other scripts that import the
  launcher no longer stops an apply run in progress.
- **Side queues**: enrichment errors (retry), "not enrichable" (sites enrichment skips, e.g. Glassdoor,
  with no description, so they can never be scored), scored below the minimum, automatically filtered
  (exclude_titles / min_salary / clearance), rejected (clear / undo), failed applies (retry / mark applied).
- Keys on a queue page: `j`/`k` move, `x` select, `a` approve, `s` approve to send, `r` reject,
  `u` undo, `o` open the posting, `?` help.
- Security: it binds to 127.0.0.1 only and rejects requests whose Host header is not localhost
  (blocks DNS rebinding). Every POST needs the per-process CSRF token that the pages embed.

The patched ApplyPilot is installed **editable** from `~/projects/ApplyPilot` (branch `local`) into
pyenv 3.13.0 and into the console's `.venv`, so the `applypilot` CLI, the runner and the console all run the
same code. Change ApplyPilot itself in the fork (one commit per patch, `local patch #N` comments, a line in
its `PATCHES.md`); change the console here.

## Which model does what (patch #44)

| Stage | Backend | Model |
|---|---|---|
| score, enrich, smart extract | HTTP (`LLM_URL` / `LLM_MODEL` in `~/.applypilot/.env`) | `claude-haiku-4-5` |
| tailor | Claude Code CLI (`claude -p`, Claude subscription) | `opus` |
| tailor judge | Claude Code CLI | `sonnet` |
| cover letters | Claude Code CLI | `opus` |

CLI calls run with no tools, no MCP servers, no user settings or hooks, and an empty working folder.
They use the Claude Code login on this Mac. A usage limit or a missing login stops the tailor or cover
run without charging the remaining jobs an attempt. Switch a stage back with `LLM_BACKEND_TAILOR=api`
(likewise `_JUDGE`, `_COVER`) or change its model with `CLAUDE_MODEL_TAILOR=sonnet`. All settings are
listed in the fork's PATCHES.md (#44) and the module docstrings.

Auto-apply runs `claude` on `ANTHROPIC_API_KEY` when it is set, and falls back to the same login when
the key is out of credit or rejected (patch #51). If the login also fails, the run result says
"Claude account problem: …" and the job stays in the queue with no attempt used.

Tests (offline, against a copy of `~/.applypilot`):

```bash
.venv/bin/python -m pytest tests/ -q        # console
bash tests/smoke.sh                         # runner
python -m pytest ~/projects/ApplyPilot/tests -q   # ApplyPilot patches (in the fork)
```

## License

AGPL-3.0-only, the same as ApplyPilot. The console imports ApplyPilot's code directly, so the combined
program is covered by the AGPL; using one license for both keeps that simple. See `LICENSE`.
