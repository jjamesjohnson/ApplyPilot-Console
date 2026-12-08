# applypilot-windmill

Runs the locally patched ApplyPilot from Windmill. See [DEPLOY.md](DEPLOY.md) for the rollout plan.

| Path | What |
|---|---|
| `applypilot_windmill/` | Runner: `python -m applypilot_windmill <command> '<json>'`. It calls ApplyPilot functions and prints one JSON result line. Commands: `pipeline`, `workday`, `apply`, `status`, `review_list`, `review_decide`, `dashboard`, `mark`, `reset_failed`, `migrate_paths`, `backup`. |
| `windmill/f/applypilot/` | Windmill scripts with `def main(...)`. Standard library only; each runs the runner in ApplyPilot's own Python environment. |
| `vendor/` | The patched ApplyPilot 0.3.0 and the exact dependency versions (made by `docker/vendor.sh`). |
| `docker/` | Worker image (Chrome, Node, Claude Code, Python 3.13 venv) and a docker compose service. |
| `tests/smoke.sh` | Offline checks against a copy of a data folder. Never starts Chrome or Claude. |

Why a subprocess instead of `import applypilot` inside Windmill: Windmill installs imports from PyPI,
which would replace the patched code with stock 0.3.0. A subprocess also avoids Python version
mismatches, and keeps ApplyPilot's signal handlers, Chrome cleanup and live terminal display away from
the worker.
