#!/usr/bin/env bash
# Offline smoke test of the runner and the Windmill scripts against a COPY of a data folder.
# Never launches Chrome or Claude, never touches the source folder.
#
#   tests/smoke.sh [data_dir] [python]
#     data_dir  default ~/.applypilot        (on the server: /data/applypilot)
#     python    default ~/.pyenv/versions/3.13.0/bin/python   (on the server: /opt/applypilot/venv/bin/python)
set -euo pipefail
cd "$(dirname "$0")/.."
SRC="${1:-$HOME/.applypilot}"
PY="${2:-$HOME/.pyenv/versions/3.13.0/bin/python}"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/data" "$T/home"
rsync -aL --exclude chrome-workers --exclude apply-workers --exclude backups --exclude 'applypilot.db*' \
  --exclude .env "$SRC/" "$T/data/"
"$PY" - "$SRC/applypilot.db" "$T/data/applypilot.db" <<'EOF'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True); out = sqlite3.connect(sys.argv[2])
src.backup(out); out.close(); src.close()
EOF

export APPLYPILOT_PYTHON="$PY" APPLYPILOT_DIR="$T/data" APPLYPILOT_HOME="$T/home" PYTHONPATH="$PWD"
"$PY" - "$PWD/windmill" "$SRC" <<'EOF'
import contextlib, importlib, io, sys
sys.path.insert(0, sys.argv[1])
fails = 0
def call(name, expect_ok=True, **kw):
    global fails
    mod = importlib.import_module(f"f.applypilot.{name}")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            r = mod.main(**kw)
        ok = True
    except Exception as e:
        r, ok = f"{type(e).__name__}: {e}", False
    good = ok == expect_ok
    fails += not good
    print(f"{'PASS' if good else 'FAIL'}  {name} {kw if len(str(kw)) < 80 else '...'}")
    if not good:
        print("      ", str(r)[:300])
    return r

st = call("status", recent=1)
call("pipeline", stages=["discover", "enrich"], dry_run=True)
call("pipeline", stages=["bogus"], expect_ok=False)
call("apply", limit=0, expect_ok=False)
rows = call("review_list", limit=2)
if isinstance(rows, list) and rows:
    call("review_decide", decisions=[{"url": rows[0]["url"], "decision": "approve"}])
    call("review_decide", decisions=[{"url": rows[0]["url"], "decision": "clear"}])
call("review_decide", decisions=[{"url": "https://not-in-db", "decision": "reject"}], expect_ok=False)
call("dashboard", show=False)
call("maintenance", action="migrate_paths", old_prefix=sys.argv[2])
call("maintenance", action="reset_failed")
call("maintenance", action="backup", keep=1)
call("maintenance", action="explode", expect_ok=False)
print("all passed" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
EOF
