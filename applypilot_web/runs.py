"""Run ApplyPilot phases as subprocesses (``python -m applypilot_windmill <cmd> '<json>'``).

Why a subprocess: ApplyPilot installs signal handlers, starts Chrome, and draws Rich output; keeping that
out of the web server means a phase can be cancelled (SIGINT to its process group) without taking the
server down. One run at a time; the runner's own file lock also guards against CLI runs in parallel.

History lives in <APPLYPILOT_DIR>/web.db, logs in <APPLYPILOT_DIR>/logs/web/<id>.log.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

RESULT_MARKER = "@@APPLYPILOT_RESULT@@ "
PIPELINE_STAGES = ("discover", "enrich", "score", "tailor", "cover", "pdf")
VALIDATION = ("strict", "normal", "lenient")
CANCEL_GRACE = (20, 20)  # seconds after SIGINT before SIGTERM, then before SIGKILL
# The apply launcher treats one Ctrl+C as "skip the current job" and a second as "stop". Cancel means stop,
# so an apply run gets a second SIGINT this many seconds after the first (local patch #47).
APPLY_STOP_GAP = 2


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_command(kind: str, opts: dict) -> tuple[str, dict, str]:
    """Validate UI options -> (runner command, kwargs, human label). Raises ValueError on bad input."""
    def _int(name, default, lo, hi):
        v = opts.get(name, default)
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number") from None
        if not lo <= v <= hi:
            raise ValueError(f"{name} must be between {lo} and {hi}")
        return v

    min_score = _int("min_score", 7, 1, 10)
    if kind in PIPELINE_STAGES or kind == "tailor_cover_pdf":
        stages = ["tailor", "cover", "pdf"] if kind == "tailor_cover_pdf" else [kind]
        validation = opts.get("validation", "normal")
        if validation not in VALIDATION:
            raise ValueError(f"validation must be one of {VALIDATION}")
        kw = {"stages": stages, "min_score": min_score, "workers": _int("workers", 1, 1, 8),
              "validation": validation, "dashboard": False}
        return "pipeline", kw, " + ".join(stages)
    if kind == "workday":
        kw = {}
        if str(opts.get("boards", "")).strip():
            kw["boards"] = _int("boards", 5, 1, 500)
        return "workday", kw, "workday" + (f" ({kw['boards']} sites)" if kw else "")
    if kind == "apply":
        limit = _int("limit", 1, 1, 50)
        kw = {"limit": limit, "min_score": min_score, "dry_run": bool(opts.get("dry_run", True)),
              "headless": bool(opts.get("headless", False)), "workers": _int("workers", 1, 1, limit),
              "model": str(opts.get("model") or "haiku")}
        if opts.get("url"):
            kw["url"] = str(opts["url"])
        label = f"apply {'1 job' if kw.get('url') else f'up to {limit}'}{' (dry run)' if kw['dry_run'] else ''}"
        return "apply", kw, label
    raise ValueError(f"unknown run kind {kind!r}")


class RunManager:
    def __init__(self, app_dir: Path, python: str, repo: Path):
        self.app_dir, self.python, self.repo = app_dir, python, repo
        self.log_dir = app_dir / "logs" / "web"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = app_dir / "web.db"
        self._lock = threading.Lock()
        self.active: dict | None = None  # {"id", "proc", "lines", "done"}
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,"
                       " label TEXT, command TEXT, args_json TEXT, status TEXT, exit_code INTEGER,"
                       " started_at TEXT, ended_at TEXT, result_json TEXT, log_path TEXT)")
            # a server restart orphans whatever was running
            db.execute("UPDATE runs SET status = 'interrupted', ended_at = ? WHERE status IN ('running', "
                       "'cancelling')", (_now(),))

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # -- queries ------------------------------------------------------------
    def history(self, limit: int = 30) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]

    def get(self, run_id: int) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(r) if r else None

    def active_id(self) -> int | None:
        a = self.active
        return a["id"] if a and not a["done"] else None

    # -- start / stop -------------------------------------------------------
    def start(self, kind: str, opts: dict) -> int:
        command, kwargs, label = build_command(kind, opts)
        with self._lock:
            if self.active_id() is not None:
                raise RuntimeError("another run is still going; wait for it or cancel it first")
            with self._db() as db:
                cur = db.execute("INSERT INTO runs (kind, label, command, args_json, status, started_at) "
                                 "VALUES (?, ?, ?, ?, 'running', ?)",
                                 (kind, label, command, json.dumps(kwargs), _now()))
                run_id = cur.lastrowid
                log_path = self.log_dir / f"{run_id:05d}_{kind}.log"
                db.execute("UPDATE runs SET log_path = ? WHERE id = ?", (str(log_path), run_id))
            env = {**os.environ, "PYTHONUNBUFFERED": "1", "TERM": "dumb", "COLUMNS": "140",
                   "APPLYPILOT_DIR": str(self.app_dir),
                   "PYTHONPATH": str(self.repo) + os.pathsep + os.environ.get("PYTHONPATH", "")}
            proc = subprocess.Popen(
                [self.python, "-P", "-m", "applypilot_windmill", command, json.dumps(kwargs)],  # -P: no cwd on sys.path
                cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True, text=True, bufsize=1,
                encoding="utf-8", errors="replace")
            self.active = {"id": run_id, "kind": kind, "proc": proc, "lines": [], "done": False, "cancel": False}
            threading.Thread(target=self._pump, args=(self.active, log_path), daemon=True).start()
            return run_id

    def _pump(self, run: dict, log_path: Path) -> None:
        proc, result = run["proc"], None
        with open(log_path, "w", encoding="utf-8") as log:
            log.write(f"# {' '.join(proc.args)}\n")
            for line in proc.stdout:
                if line.startswith(RESULT_MARKER):
                    try:
                        result = json.loads(line[len(RESULT_MARKER):])
                    except ValueError:
                        pass
                log.write(line)
                log.flush()
                run["lines"].append(line.rstrip("\n"))
        code = proc.wait()
        status = "cancelled" if run["cancel"] else ("ok" if code == 0 and (result or {}).get("ok", True)
                                                     else "error")
        with self._db() as db:
            db.execute("UPDATE runs SET status = ?, exit_code = ?, ended_at = ?, result_json = ? WHERE id = ?",
                       (status, code, _now(), json.dumps(result) if result else None, run["id"]))
        run["done"] = True

    def cancel(self, run_id: int) -> bool:
        run = self.active
        if not run or run["id"] != run_id or run["done"]:
            return False
        run["cancel"] = True
        with self._db() as db:
            db.execute("UPDATE runs SET status = 'cancelling' WHERE id = ?", (run_id,))
        threading.Thread(target=self._escalate, args=(run,), daemon=True).start()
        return True

    def _escalate(self, run: dict) -> None:
        pgid = os.getpgid(run["proc"].pid)
        steps = [(signal.SIGINT, CANCEL_GRACE[0]), (signal.SIGTERM, CANCEL_GRACE[1]), (signal.SIGKILL, 0)]
        if run.get("kind") == "apply":
            steps.insert(0, (signal.SIGINT, APPLY_STOP_GAP))  # skip, then stop
        for sig, wait in steps:
            if run["proc"].poll() is not None:
                return
            run["lines"].append(f"[console] sending {sig.name} to the run")
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return
            deadline = time.time() + wait
            while time.time() < deadline and run["proc"].poll() is None:
                time.sleep(0.5)

    def lines_since(self, run_id: int, start: int) -> tuple[list[str], bool]:
        """Live lines for the active run, else the saved log. Returns (lines, finished)."""
        run = self.active
        if run and run["id"] == run_id:
            done = run["done"]  # read first: done is set only after the last line was appended
            return run["lines"][start:], done
        rec = self.get(run_id)
        if not rec or not rec.get("log_path"):
            return [], True
        try:
            lines = Path(rec["log_path"]).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        return lines[start:], True
