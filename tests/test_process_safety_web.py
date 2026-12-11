"""Patch #47 (web half): Cancel on an apply run must stop it, not only skip the current job. Offline.

The apply launcher treats one SIGINT as "skip the current job" and a second as "stop". The ApplyPilot half
of patch #47 (cleanup never kills a run it does not own) is tested in the fork: tests/test_process_safety.py.

    .venv/bin/python -m pytest tests/test_process_safety_web.py -q
"""
from __future__ import annotations

import signal


def test_web_cancel_of_apply_sends_skip_then_stop(monkeypatch):
    from applypilot_web import runs

    sent = []

    class Proc:
        pid = 777
        def poll(self):
            return 0 if len(sent) >= 2 else None  # exits after the second SIGINT ("stop")

    monkeypatch.setattr(runs.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(runs.os, "killpg", lambda pgid, sig: sent.append(sig))
    monkeypatch.setattr(runs, "APPLY_STOP_GAP", 0)
    monkeypatch.setattr(runs, "CANCEL_GRACE", (0, 0))
    mgr = runs.RunManager.__new__(runs.RunManager)

    mgr._escalate({"kind": "apply", "proc": Proc(), "lines": []})
    assert sent == [signal.SIGINT, signal.SIGINT]

    sent.clear()

    class Other(Proc):
        def poll(self):
            return 0 if sent else None

    mgr._escalate({"kind": "tailor", "proc": Other(), "lines": []})
    assert sent == [signal.SIGINT]  # other phases: one SIGINT, unchanged
