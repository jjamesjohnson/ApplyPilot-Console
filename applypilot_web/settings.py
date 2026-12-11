"""Console-editable settings that live in searches.yaml.

Only the wage floor (`min_salary`, annual USD, 0 = off) for now. The file is hand-edited and full of
comments, so it is never re-serialised: the top-level `min_salary:` line is replaced in place (or
appended, with a short comment, when missing) and the file is swapped in atomically.
"""

from __future__ import annotations

import os
import re
import tempfile

from applypilot import config
from applypilot.salary import load_floor, rescreen_wage

MAX_SALARY = 10_000_000
_LINE = re.compile(r"^min_salary:[^\n]*$", re.M)
_APPENDED = ("\n# Wage floor, annual USD (set from the web console). Jobs whose posted pay tops out\n"
             "# below this are dropped as low_wage; jobs with no posted pay are not affected. 0 = off.\n")


def get_min_salary() -> int:
    return load_floor()


def parse_min_salary(value) -> int:
    """Accept 100000, "100,000", "$100k", "" (= 0). Raises ValueError."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise ValueError("min_salary must be a number")
    if isinstance(value, (int, float)):
        n = value
    else:
        s = value.strip().lower().replace(",", "").replace("$", "").replace("_", "")
        mult = 1000 if s.endswith("k") else 1
        try:
            n = float(s.rstrip("k")) * mult
        except ValueError:
            raise ValueError("min_salary must be a number") from None
    n = int(round(n))
    if not 0 <= n <= MAX_SALARY:
        raise ValueError(f"min_salary must be between 0 and {MAX_SALARY:,}")
    return n


def set_min_salary(value, conn) -> dict:
    """Write min_salary to searches.yaml, then re-apply the floor to stored jobs right away."""
    n = parse_min_salary(value)
    path = config.SEARCH_CONFIG_PATH
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    before = load_floor()
    line = f"min_salary: {n}"
    if _LINE.search(text):
        text = _LINE.sub(line, text, count=1)
    else:
        text = (text.rstrip("\n") + "\n" if text else "") + _APPENDED + line + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".searches.", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    after = load_floor()
    if after != n:  # e.g. a second min_salary key nested elsewhere won; never report a value that isn't live
        raise RuntimeError(f"wrote min_salary: {n} but searches.yaml still reads {after}")
    demoted, restored = rescreen_wage(conn, n)
    return {"min_salary": n, "previous": before, "demoted": demoted, "restored": restored}
