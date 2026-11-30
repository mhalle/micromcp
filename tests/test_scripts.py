"""pytest entry point for the script-style suites.

Each suite is a self-contained script that prints PASS/FAIL lines and exits
non-zero on any failure; that style stays because it doubles as runnable
documentation. Here each one becomes a pytest case, run in its own process
from this directory (the gunicorn cases import their own module by name), with
markers so CI can pick the subset an environment can support:

    pytest -m unit              # stdlib only, no optional dependencies
    pytest -m "not interop"     # everything that needs no mcp client

Three groups are opt-in: a plain `pytest` leaves them out (pyproject's
addopts), because each needs more than the test dependency group, and the
network the first time. Each directory's README says what it needs.

    pytest -m official          # the official conformance suite (Node)
    pytest -m clients           # other implementations' clients (Node, uv, --group clients)
    pytest -m live              # real web servers, queue workers, OAuth (--group live)

Asking for one of them means it should run, so a missing prerequisite is a
failure there, not a skip that reads as green (MICROMCP_REQUIRE=0 restores
the skip).
"""
import os
import pathlib
import subprocess
import sys

import pytest

HERE = pathlib.Path(__file__).parent

SUITES = [
    ("test_micromcp.py", ["unit"], 120),
    ("ergonomics.py", ["unit"], 60),
    ("test_ui.py", ["unit"], 60),
    ("test_content.py", ["unit"], 60),
    ("test_identity.py", ["unit"], 60),
    ("test_skills.py", ["unit"], 60),
    ("test_fallback.py", ["unit"], 60),
    ("test_guards.py", ["unit"], 60),
    ("test_apps.py", ["unit"], 60),
    ("test_task_store.py", ["unit"], 60),
    ("test_tasks.py", ["unit"], 120),
    ("test_tasks_wire.py", ["unit"], 120),
    ("test_task_runner.py", ["unit"], 120),
    ("test_django_tasks.py", ["unit"], 120),
    ("test_django_tasks_wire.py", ["unit"], 120),
    ("test_queue_runner.py", ["unit"], 120),
    ("test_celery_tasks.py", ["unit"], 180),
    ("test_queues_wire.py", ["unit"], 180),
    ("test_ask.py", ["unit"], 120),
    ("test_ask_wire.py", ["unit"], 120),
    ("test_adapter_seams.py", ["unit"], 120),
    ("test_django_app.py", ["unit"], 180),
    ("conform.py", ["conform"], 60),
    ("interop.py", ["interop", "server"], 120),
    ("test_asgi.py", ["interop", "server"], 180),
    ("test_progress.py", ["interop", "server"], 180),
    ("test_legacy.py", ["interop", "server"], 180),
    ("test_oauth.py", ["server"], 120),
    ("test_oauth_sdk.py", ["interop", "server"], 180),
    ("harnesses.py", ["server"], 240),
    ("test_hardening.py", ["server", "interop"], 600),
    ("test_defender.py", ["server"], 300),
    ("official/run.py", ["official"], 900),
    ("clients/python_clients.py", ["clients"], 600),
    ("clients/legacy_v1.py", ["clients"], 300),
    ("clients/ts_tasks.py", ["clients"], 600),
    ("live/celery_queue.py", ["live"], 300),
    ("live/django_queue.py", ["live"], 300),
    ("live/django_app.py", ["live"], 600),
]

OPT_IN = {"official", "clients", "live"}


def _summarize(stdout: str, stderr: str) -> str:
    """The lines a reader needs: every FAIL/REJECTED with its got/want, the
    final tally, and the tail of stderr — not 40 lines of PASS."""
    lines = stdout.splitlines()
    keep = []
    for i, line in enumerate(lines):
        if "FAIL" in line or "REJECTED" in line or "Error" in line:
            keep.extend(lines[i:i + 3])
    keep.extend(lines[-3:])
    return "\n".join(keep) + ("\n--- stderr ---\n" + stderr[-2000:] if stderr else "")


@pytest.mark.parametrize(
    "script",
    [pytest.param(name, marks=[getattr(pytest.mark, m) for m in marks], id=name.removesuffix(".py"))
     for name, marks, _ in SUITES],
)
def test_suite(script):
    marks, timeout = next((m, t) for n, m, t in SUITES if n == script)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    if OPT_IN & set(marks):
        env.setdefault("MICROMCP_REQUIRE", "1")
    try:
        proc = subprocess.run([sys.executable, str(HERE / script)], cwd=HERE, env=env,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr or b"").decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        pytest.fail(f"{script} hung for {timeout}s\n{_summarize(out, err)}", pytrace=False)
    assert proc.returncode == 0, \
        f"{script} exited {proc.returncode}\n{_summarize(proc.stdout, proc.stderr)}"
