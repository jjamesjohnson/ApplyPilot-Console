#!/usr/bin/env bash
# Offline smoke test of the runner (python -m applypilot_runner) against a COPY of a data folder.
# Never launches Chrome or Claude, never touches the source folder.
#
#   tests/smoke.sh [data_dir] [python]
#     data_dir  default ~/.applypilot
#     python    default ~/.pyenv/versions/3.13.0/bin/python  (the interpreter with the ApplyPilot fork installed)
set -euo pipefail
cd "$(dirname "$0")/.."
SRC="${1:-$HOME/.applypilot}"
PY="${2:-$HOME/.pyenv/versions/3.13.0/bin/python}"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/data" "$T/home"
rsync -aL --exclude chrome-workers --exclude apply-workers --exclude backups --exclude 'applypilot.db*' \
  --exclude .env "$SRC/" "$T/data/"
"$PY" - "$SRC/applypilot.db" "$T/data/applypilot.db" <<'PYEOF'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); out = sqlite3.connect(sys.argv[2])
src.backup(out); out.close(); src.close()
PYEOF

export APPLYPILOT_DIR="$T/data" APPLYPILOT_HOME="$T/home" PYTHONPATH="$PWD"
"$PY" - "$PY" "$SRC" <<'PYEOF'
import json, subprocess, sys
PY, OLD_PREFIX = sys.argv[1], sys.argv[2]
MARKER = "@@APPLYPILOT_RESULT@@ "
fails = 0
def call(cmd, expect_ok=True, **kw):
    global fails
    out = subprocess.run([PY, "-P", "-m", "applypilot_runner", cmd, json.dumps(kw)],
                         capture_output=True, text=True, timeout=300).stdout
    lines = [l for l in out.splitlines() if l.startswith(MARKER)]
    r = json.loads(lines[-1][len(MARKER):]) if lines else {"ok": False, "error": "no result line"}
    good = bool(r.get("ok", True)) == expect_ok
    fails += not good
    print(f"{'PASS' if good else 'FAIL'}  {cmd} {kw if len(str(kw)) < 80 else '...'}")
    if not good:
        print("      ", str(r)[:300])
    return r

call("status", recent=1)
call("pipeline", stages=["discover", "enrich"], dry_run=True)
call("pipeline", stages=["bogus"], expect_ok=False)
call("apply", limit=0, expect_ok=False)
rows = call("review_list", limit=2).get("jobs") or []
if rows:
    call("review_decide", decisions=[{"url": rows[0]["url"], "decision": "approve"}])
    call("review_decide", decisions=[{"url": rows[0]["url"], "decision": "clear"}])
call("review_decide", decisions=[{"url": "https://not-in-db", "decision": "reject"}], expect_ok=False)
call("dashboard")
call("migrate_paths", old_prefix=OLD_PREFIX)
call("reset_failed")
call("backup", keep=1)
call("explode", expect_ok=False)
print("all passed" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
PYEOF
