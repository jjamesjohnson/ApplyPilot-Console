"""python -m applypilot_web [--port 8765] [--min-score 7] [--data-dir ~/.applypilot] [--no-open]"""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser(prog="applypilot-web", description="Local web console for ApplyPilot.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--min-score", type=int, default=7, help="score threshold for the review queue (default 7)")
    ap.add_argument("--data-dir", default=os.environ.get("APPLYPILOT_DIR", str(Path.home() / ".applypilot")))
    ap.add_argument("--no-open", action="store_true", help="do not open a browser tab")
    args = ap.parse_args()

    # must be set before anything imports applypilot.config
    os.environ["APPLYPILOT_DIR"] = str(Path(args.data_dir).expanduser())
    os.environ["APPLYPILOT_WEB_PORT"] = str(args.port)
    os.environ["APPLYPILOT_WEB_MIN_SCORE"] = str(args.min_score)

    import uvicorn

    url = f"http://127.0.0.1:{args.port}/"
    if not args.no_open:
        threading.Timer(1.5, webbrowser.open, args=(url,)).start()
    print(f"ApplyPilot console on {url}  (data: {os.environ['APPLYPILOT_DIR']}; Ctrl-C to stop)")
    uvicorn.run("applypilot_web.app:app", host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
