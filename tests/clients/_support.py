"""What the three client suites share: the check/tally style of the other
suites, the skip-or-require rule for missing prerequisites, and starting and
always stopping the fixture servers.

Not a suite itself (the leading underscore keeps it out of every runner).
"""
import asyncio
import contextlib
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
FIXTURE = HERE / "fixture_server.py"

# CI sets this: there a missing client or tool means the suite did not run,
# which must not read as green.
REQUIRE = os.environ.get("MICROMCP_REQUIRE") == "1"

OK = FAIL = 0
PREFIX = ""


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {PREFIX}{label}", flush=True)
    if not good:
        print(f"        got  {got!r}\n        want {want!r}", flush=True)


async def acheck(label, fn, want, timeout=30):
    """check() on what an async step returns. An exception or a hang is a
    FAIL for this one step, not the end of the suite: the next steps still
    say what works."""
    try:
        got = await asyncio.wait_for(fn(), timeout)
    except Exception as e:  # noqa: BLE001 - reported as the got value
        got = f"raised {type(e).__name__}: {e}".replace("\n", " ")[:400]
    check(label, got, want)


def tally():
    print(f"\n{OK} passed, {FAIL} failed", flush=True)
    return 1 if FAIL else 0


def skip(what):
    """A prerequisite is missing: exit 0 with a SKIP line, or 1 under
    MICROMCP_REQUIRE=1."""
    if REQUIRE:
        print(f"FAIL  {what} (MICROMCP_REQUIRE=1: a missing prerequisite is a failure)",
              flush=True)
        sys.exit(1)
    print(f"SKIP  {what}", flush=True)
    sys.exit(0)


def missing_modules(*names):
    """The importable-or-not test for prerequisites, without importing them
    (fastmcp_tasks registers itself on import)."""
    import importlib.util
    return [n for n in names if importlib.util.find_spec(n) is None]


def versions(dists):
    """{distribution: installed version or None}."""
    from importlib.metadata import PackageNotFoundError, version
    out = {}
    for d in dists:
        try:
            out[d] = version(d)
        except PackageNotFoundError:
            out[d] = None
    return out


PARSE_TALLY = re.compile(r"^(\d+) passed, (\d+) failed$", re.M)


def parse_tally(text):
    """(passed, failed) from a child's last tally line, or None."""
    found = PARSE_TALLY.findall(text)
    return tuple(map(int, found[-1])) if found else None


# ── servers ──────────────────────────────────────────────────────────────────
class Servers:
    """Starts fixture servers in parallel, each in its own process with this
    interpreter, and stops every one of them on exit, whatever happened.

        with Servers({"asgi": ["--kind", "asgi"], ...}) as urls:
            urls["asgi"]   # http://127.0.0.1:<port>/mcp
    """

    def __init__(self, specs, startup=30):
        self.specs, self.startup = specs, startup
        self.procs, self.logs, self.urls = {}, {}, {}

    def __enter__(self):
        try:
            for name, args in self.specs.items():
                log = tempfile.TemporaryFile()
                self.logs[name] = log
                self.procs[name] = subprocess.Popen(
                    [sys.executable, str(FIXTURE), *args], stdout=subprocess.PIPE,
                    stderr=log, stdin=subprocess.DEVNULL, text=True, cwd=HERE)
            for name, proc in self.procs.items():
                port = self._ready(name, proc)
                self.urls[name] = f"http://127.0.0.1:{port}/mcp"
        except BaseException:
            self.stop()
            raise
        return self.urls

    def _ready(self, name, proc):
        line = []
        t = threading.Thread(target=lambda: line.append(proc.stdout.readline()), daemon=True)
        t.start()
        t.join(self.startup)
        m = re.match(r"READY (\d+)", line[0]) if line else None
        if not m:
            raise RuntimeError(f"fixture server {name!r} did not start:\n{self.log_tail(name)}")
        # Drain anything else it prints, so a full pipe can never block it.
        threading.Thread(target=proc.stdout.read, daemon=True).start()
        return int(m.group(1))

    def log_tail(self, name, n=3000):
        log = self.logs.get(name)
        if log is None or log.closed:
            return ""
        log.seek(0)
        return log.read().decode(errors="replace")[-n:]

    def stop(self):
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 5
        for proc in self.procs.values():
            try:
                proc.wait(max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def __exit__(self, *exc):
        self.stop()
        for name, log in self.logs.items():
            # A traceback in a server log explains a FAIL the client only saw
            # as a dropped connection.
            tail = self.log_tail(name)
            if "Traceback" in tail:
                print(f"\n-- server {name!r} logged an exception:\n{tail}", flush=True)
            log.close()
        return False


def run_logged(cmd, *, timeout, env=None, cwd=None):
    """Run a child to completion, echoing its output as it arrives; returns
    (returncode, full output). A child past its timeout is killed."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, env=env, cwd=cwd)
    out = []
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        for line in proc.stdout:
            out.append(line)
            print(line, end="", flush=True)
        proc.wait()
    finally:
        timer.cancel()
        with contextlib.suppress(Exception):
            proc.kill()
    return proc.returncode, "".join(out)


# What fixture_server.py's "interop" registry publishes, for the list checks.
INSTRUCTIONS = "Test server for client interop."
INTEROP_TOOLS = sorted([
    "add", "echo", "boom", "rpc_boom", "picture", "stream_progress", "slow_square", "sync_poll",
    "task_boom", "task_rpc_error", "must_task", "long_running", "quick_task", "cleanup",
    "two_rounds", "fallback", "long_job"])
