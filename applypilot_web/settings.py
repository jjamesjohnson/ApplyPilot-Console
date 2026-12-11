"""Console-editable settings that live in searches.yaml.

The wage floor (`min_salary`, annual USD, 0 = off) and the salary ask bump (`salary_ask_bump`, annual
USD added to the floor for the apply agent's desired-salary answer when a job posts no pay; patch #45).
The file is hand-edited and full of comments, so it is never re-serialised: the top-level `key:` line is
replaced in place (or appended, with a short comment, when missing) and the file is swapped in atomically.
"""

from __future__ import annotations

import os
import re
import tempfile

from applypilot import config
from applypilot.salary import load_ask_bump, load_floor, rescreen_wage

MAX_SALARY = 10_000_000
_APPENDED = ("\n# Wage floor, annual USD (set from the web console). Jobs whose posted pay tops out\n"
             "# below this are dropped as low_wage; jobs with no posted pay are not affected. 0 = off.\n")
_APPENDED_BUMP = ("\n# Salary ask (set from the web console): when a job posts no pay, the apply agent answers\n"
                  "# desired salary = min_salary + this. With a posted range it answers halfway between\n"
                  "# min_salary and the top of the range.\n")
MAX_BUMP = 1_000_000


def get_min_salary() -> int:
    return load_floor()


def get_salary_ask_bump() -> int:
    return load_ask_bump()


def parse_min_salary(value, name: str = "min_salary", limit: int = MAX_SALARY) -> int:
    """Accept 100000, "100,000", "$100k", "" (= 0). Raises ValueError."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    if isinstance(value, (int, float)):
        n = value
    else:
        s = value.strip().lower().replace(",", "").replace("$", "").replace("_", "")
        mult = 1000 if s.endswith("k") else 1
        try:
            n = float(s.rstrip("k")) * mult
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
    n = int(round(n))
    if not 0 <= n <= limit:
        raise ValueError(f"{name} must be between 0 and {limit:,}")
    return n


def _write_key(key: str, n: int, appended: str) -> None:
    """Replace (or append) the top-level `key: n` line in searches.yaml, atomically."""
    path = config.SEARCH_CONFIG_PATH
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line_re = re.compile(rf"^{re.escape(key)}:[^\n]*$", re.M)
    line = f"{key}: {n}"
    if line_re.search(text):
        text = line_re.sub(line, text, count=1)
    else:
        text = (text.rstrip("\n") + "\n" if text else "") + appended + line + "\n"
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


def set_min_salary(value, conn) -> dict:
    """Write min_salary to searches.yaml, then re-apply the floor to stored jobs right away."""
    n = parse_min_salary(value)
    before = load_floor()
    _write_key("min_salary", n, _APPENDED)
    after = load_floor()
    if after != n:  # e.g. a second min_salary key nested elsewhere won; never report a value that isn't live
        raise RuntimeError(f"wrote min_salary: {n} but searches.yaml still reads {after}")
    demoted, restored = rescreen_wage(conn, n)
    return {"min_salary": n, "previous": before, "demoted": demoted, "restored": restored}


def set_salary_ask_bump(value) -> dict:
    """Write salary_ask_bump to searches.yaml (patch #45). The next apply run uses it."""
    n = parse_min_salary(value, "salary_ask_bump", MAX_BUMP)
    before = load_ask_bump()
    _write_key("salary_ask_bump", n, _APPENDED_BUMP)
    after = load_ask_bump()
    if after != n:
        raise RuntimeError(f"wrote salary_ask_bump: {n} but searches.yaml still reads {after}")
    return {"salary_ask_bump": n, "previous_bump": before}
