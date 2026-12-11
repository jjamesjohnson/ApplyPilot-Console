"""python -m applypilot_windmill <command> ['<json object of arguments>']

ApplyPilot's own output (Rich tables, progress) goes to stdout as usual, so it shows up in the job log.
The result is printed last, on one line that starts with RESULT_MARKER, so callers can find it among
the log lines. Exit code 0 = ok, 2 = bad arguments or missing setup, 1 = unexpected error.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

RESULT_MARKER = "@@APPLYPILOT_RESULT@@ "


def _emit(result: dict) -> None:
    sys.stdout.flush()
    print(RESULT_MARKER + json.dumps(result, default=str), flush=True)


def main(argv: list[str]) -> int:
    # Must be set before anything imports applypilot.config (it reads APPLYPILOT_DIR at import time).
    os.environ.setdefault("APPLYPILOT_DIR", str(Path.home() / ".applypilot"))
    # Rich: no live redraws or colour codes in a log file.
    os.environ.setdefault("TERM", "dumb")
    os.environ.setdefault("COLUMNS", "120")

    # INFO from applypilot modules (crawl progress, rotation picks) -- the CLI
    # sets this up in cli.py; the runner did not, so only WARNING+ reached logs.
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    for noisy in ("httpx", "httpcore", "urllib3", "openai", "anthropic", "LiteLLM", "litellm"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from applypilot_windmill.commands import COMMANDS, CommandError

    if len(argv) < 1 or argv[0] not in COMMANDS:
        _emit({"ok": False, "error": f"usage: python -m applypilot_windmill <{'|'.join(COMMANDS)}> ['<json args>']"})
        return 2
    try:
        kwargs = json.loads(argv[1]) if len(argv) > 1 and argv[1].strip() else {}
        if not isinstance(kwargs, dict):
            raise ValueError("arguments must be a JSON object")
    except ValueError as e:
        _emit({"ok": False, "error": f"bad arguments: {e}"})
        return 2

    try:
        result = COMMANDS[argv[0]](**kwargs)
    except CommandError as e:
        _emit({"ok": False, "error": str(e)})
        return 2
    except TypeError as e:  # unknown/missing keyword argument
        if "argument" in str(e):
            _emit({"ok": False, "error": f"bad arguments for {argv[0]}: {e}"})
            return 2
        raise
    except SystemExit as e:  # ApplyPilot's own checks call SystemExit / typer.Exit
        _emit({"ok": False, "error": f"ApplyPilot stopped with exit code {e.code}; see the log above"})
        return 1
    except Exception as e:
        traceback.print_exc()
        _emit({"ok": False, "error": f"{type(e).__name__}: {e}"})
        return 1
    _emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
